"""OpenCode HarnessAdapter — process-bound serve + loopback HTTP/SSE."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from tth_types.adapter import (
    HarnessInteractionRequest,
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
    SteerRequest,
    TurnRequest,
)
from tth_types.enums import ApprovalDecision, ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.events import HarnessEvent, InteractionRequestedPayload
from tth_types.harness import (
    CanonicalQuestion,
    HarnessCapabilities,
    HarnessConfiguration,
    InteractionAnswer,
)
from tth_types.model_calls import TurnModelCallsReport, TurnModelCallsStatus

from tth_opencode.harness.argv import build_opencode_argv
from tth_opencode.harness.compatibility import (
    OpenCodeReleaseRecord,
    enforce_published_operation,
)
from tth_opencode.harness.model_calls import await_turn_model_calls
from tth_opencode.harness.normalizer import OpenCodeNormalizer
from tth_opencode.harness.permissions import (
    CONFIG_CONTENT_ENV,
    AgentRules,
    asking_config_content,
)
from tth_opencode.harness.probe import opencode_agent, probe_opencode, require_advertised_mode
from tth_opencode.harness.schemas import OpenCodeHealth, OpenCodeSession
from tth_opencode.runtime.handle import ProcessHandle
from tth_opencode.shared.questions import canonical_answer_values, canonical_questions
from tth_opencode.shared.sse_decoder import SseDecoder

logger = logging.getLogger(__name__)

HttpClientFactory = Callable[[str], Any]

# Startup polls /global/health this many times, this far apart; a stalled
# response must not consume the whole startup budget, so each gets its own timeout.
HEALTH_ATTEMPTS = 50
HEALTH_RETRY_INTERVAL_SECONDS = 0.1
HEALTH_REQUEST_TIMEOUT_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class _PendingPermission:
    request_id: str


@dataclass(frozen=True, slots=True)
class _PendingQuestion:
    request_id: str
    questions: tuple[CanonicalQuestion, ...]


_PendingInteraction = _PendingPermission | _PendingQuestion


def _mapping(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in cast(dict[object, object], value).items()}


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _opencode_model_ref(model: str) -> dict[str, str]:
    """Map `provider/model` strings to OpenCode's prompt_async model object."""
    if "/" not in model:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "opencode model must be providerID/modelID",
            details={"model": model},
        )
    provider_id, model_id = model.split("/", 1)
    if not provider_id or not model_id:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "opencode model must be providerID/modelID",
            details={"model": model},
        )
    return {"providerID": provider_id, "modelID": model_id}


class OpenCodeAdapter:
    """Process-bound OpenCode adapter. One instance per conversation runtime."""

    kind: HarnessKind = HarnessKind.OPENCODE

    def __init__(self, *, http_client_factory: HttpClientFactory | None = None) -> None:
        self._http_client_factory = http_client_factory
        self._process: ProcessHandle | None = None
        self._port: int | None = None
        self._base_url: str | None = None
        self._client: Any | None = None
        self._sse_task: asyncio.Task[None] | None = None
        self._normalizer = OpenCodeNormalizer()
        self._release: OpenCodeReleaseRecord | None = None
        self._capabilities: HarnessCapabilities | None = None
        self._agent_rules: AgentRules = {}
        self._session: HarnessSession | None = None
        self._event_q: asyncio.Queue[HarnessEvent | HarnessInteractionRequest | None] = (
            asyncio.Queue()
        )
        self._pending_interactions: dict[UUID, _PendingInteraction] = {}
        self._closed = False
        self._turn_options: dict[str, Any] = {}
        self._connected_event = asyncio.Event()
        self._yolo = False
        self._redaction_patterns: tuple[str, ...] = ()
        self._turn_message_ids: dict[UUID, list[str]] = {}

    def bind_process(self, process: ProcessHandle) -> None:
        self._process = process

    def set_redaction_patterns(self, patterns: tuple[str, ...]) -> None:
        self._normalizer.set_redaction_patterns(patterns)
        self._redaction_patterns = patterns

    def import_seen(
        self,
        native_ids: frozenset[str],
        stream_offsets: frozenset[str],
    ) -> None:
        self._normalizer.import_seen(native_ids, stream_offsets)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return self._normalizer.export_seen()

    def build_argv(self, config: HarnessConfiguration) -> tuple[str, ...]:
        del config
        if self._port is None:
            self._port = _allocate_loopback_port()
        return build_opencode_argv(port=self._port)

    def build_environment(self, config: HarnessConfiguration) -> dict[str, str]:
        """Have the server ask before commands and edits, unless ``yolo`` allows them all."""
        if config.yolo:
            return {}
        inherited = os.environ.get(CONFIG_CONTENT_ENV)
        return {CONFIG_CONTENT_ENV: asking_config_content(self._agent_rules, inherited)}

    def prepare_port(self, port: int | None = None) -> int:
        """Test hook: set/allocate the serve port before build_argv/spawn."""
        self._port = port if port is not None else _allocate_loopback_port()
        return self._port

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        caps, release, self._agent_rules = await probe_opencode(config)
        self._capabilities = caps
        self._release = release
        return caps

    def preflight_operation(self, mode: Literal["create", "resume"]) -> None:
        if self._release is None:
            raise DomainError(
                ErrorCode.INVALID_STATE, "opencode adapter must be probed before operation"
            )
        enforce_published_operation(self._release, mode=mode)

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        self.preflight_operation("create")
        self._require_advertised_mode(request.configuration)
        await self._ensure_http()
        await self._wait_healthy()
        await self._attach_mcp_servers(request.configuration)
        await self._open_events()
        assert self._client is not None
        self._yolo = request.configuration.yolo
        response = await self._client.post(
            "/session",
            json={"directory": request.launch.working_directory},
        )
        self._raise_http(response, "POST /session")
        session_body = OpenCodeSession.model_validate(response.json())
        self._normalizer.set_session(session_body.id, resync=False)
        session = HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.OPENCODE,
            native_session_id=session_body.id,
            model=request.configuration.model,
            mode=request.configuration.mode,
            effort=request.configuration.effort,
        )
        self._session = session
        return session

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        self.preflight_operation("resume")
        self._require_advertised_mode(request.configuration)
        await self._ensure_http()
        await self._wait_healthy()
        await self._attach_mcp_servers(request.configuration)
        await self._open_events()
        assert self._client is not None
        self._yolo = request.configuration.yolo
        self._normalizer.set_session(request.native_session_id, resync=True)
        response = await self._client.get(f"/session/{request.native_session_id}")
        if response.status_code == 404:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "opencode session not found for resume",
                details={"native_session_id": request.native_session_id},
            )
        self._raise_http(response, "GET /session/{id}")
        session_body = OpenCodeSession.model_validate(response.json())
        if session_body.id != request.native_session_id:
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                "opencode resume session id mismatch",
            )
        self._normalizer.set_session(session_body.id, resync=False)
        session = HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.OPENCODE,
            native_session_id=session_body.id,
            model=request.configuration.model,
            mode=request.configuration.mode,
            effort=request.configuration.effort,
        )
        self._session = session
        return session

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        self._require_session(session)
        assert self._client is not None
        if not session.native_session_id:
            raise DomainError(ErrorCode.INVALID_STATE, "session has no native_session_id")
        message_id = f"msg_{uuid4().hex}"
        self._turn_message_ids[request.turn_id] = [message_id]
        self._normalizer.begin_turn(request.turn_id, root_message_id=message_id)
        # A steer is answered with the turn's model, agent and variant.
        self._turn_options = {}
        model = request.model or session.model
        if model:
            self._turn_options["model"] = _opencode_model_ref(model)
        agent = opencode_agent(session.mode)
        if agent:
            self._turn_options["agent"] = agent
        if session.effort:
            self._turn_options["variant"] = session.effort
        payload: dict[str, Any] = {
            "parts": [{"type": "text", "text": request.prompt}],
            "messageID": message_id,
            **self._turn_options,
        }
        try:
            response = await self._client.post(
                f"/session/{session.native_session_id}/prompt_async",
                json=payload,
            )
            self._raise_http(response, "POST /session/{id}/prompt_async")
        except BaseException:
            self._turn_message_ids.pop(request.turn_id, None)
            raise

    async def steer(self, session: HarnessSession, request: SteerRequest) -> bool:
        """Post the steer into the busy session; OpenCode answers it within the turn."""
        self._require_session(session)
        if self._release is None or not self._release.capabilities.supports_steer:
            return False
        enforce_published_operation(self._release, mode="steer")
        if self._client is None or not self._normalizer.turn_active:
            return False
        message_id = f"msg_{uuid4().hex}"
        self._normalizer.steer_sent(message_id)
        try:
            response = await self._client.post(
                f"/session/{session.native_session_id}/prompt_async",
                json={
                    "parts": [{"type": "text", "text": request.prompt}],
                    "messageID": message_id,
                    **self._turn_options,
                },
            )
            self._raise_http(response, "POST /session/{id}/prompt_async")
        except BaseException:
            await self._emit_many(self._normalizer.steer_rejected(message_id))
            raise
        ids = self._turn_message_ids.get(request.turn_id)
        if ids is not None:
            ids.append(message_id)
        return True

    async def turn_model_calls(
        self, session: HarnessSession, turn_id: UUID
    ) -> TurnModelCallsReport:
        """What OpenCode sent its model on each call of an ended turn, read
        from ``opencode.db`` (``ModelCallReader``)."""
        message_ids = self._turn_message_ids.get(turn_id)
        session_id = session.native_session_id
        if message_ids is None or not session_id:
            return TurnModelCallsReport(
                status=TurnModelCallsStatus.UNAVAILABLE,
                reason="The turn is not one this OpenCode session ran.",
            )
        return await await_turn_model_calls(
            session_id=session_id,
            message_ids=tuple(message_ids),
            turn_id=turn_id,
            redaction_patterns=self._redaction_patterns,
        )

    async def interrupt(self, session: HarnessSession) -> None:
        self._require_session(session)
        if self._release is not None and self._release.capabilities.supports_interrupt:
            enforce_published_operation(self._release, mode="interrupt")
        assert self._client is not None
        # Abort before rejecting what is pending: a rejected permission lets the
        # model carry on, and it can finish the turn before a later abort lands.
        if session.native_session_id:
            with contextlib.suppress(Exception):
                await self._client.post(f"/session/{session.native_session_id}/abort")
        for interaction_id in list(self._pending_interactions):
            pending = self._pending_interactions.pop(interaction_id)
            with contextlib.suppress(Exception):
                if isinstance(pending, _PendingQuestion):
                    await self._client.post(f"/question/{pending.request_id}/reject")
                else:
                    await self._client.post(
                        f"/session/{session.native_session_id}/permissions/{pending.request_id}",
                        json={"response": "reject"},
                    )

    async def answer_interaction(
        self,
        session: HarnessSession,
        answer: InteractionAnswer,
    ) -> None:
        self._require_session(session)
        assert self._client is not None
        pending = self._pending_interactions.get(answer.interaction_id)
        if pending is None:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "no pending interaction for answer",
                details={"interaction_id": str(answer.interaction_id)},
            )
        del self._pending_interactions[answer.interaction_id]
        if isinstance(pending, _PendingQuestion):
            values = canonical_answer_values(answer, pending.questions)
            answers = [values[question.id] for question in pending.questions]
            response = await self._client.post(
                f"/question/{pending.request_id}/reply",
                json={"answers": answers},
            )
            self._raise_http(response, "POST question reply")
            return
        decision = answer.decision
        if decision is ApprovalDecision.CANCEL:
            # CANCEL denies and ends the turn: abort it like an interrupt, so
            # OpenCode reports MessageAbortedError and the turn is interrupted.
            # Abort first: after a plain reject the model can finish the turn
            # before the abort lands. The reject only tidies up: the abort may
            # already have settled this permission.
            await self.interrupt(session)
            with contextlib.suppress(Exception):
                await self._client.post(
                    f"/session/{session.native_session_id}/permissions/{pending.request_id}",
                    json={"response": "reject"},
                )
            return
        if decision in {ApprovalDecision.ALLOW_ONCE, ApprovalDecision.ALLOW_SESSION}:
            response_value = "once"
        else:
            response_value = "reject"
        response = await self._client.post(
            f"/session/{session.native_session_id}/permissions/{pending.request_id}",
            json={"response": response_value},
        )
        self._raise_http(response, "POST permissions")

    def events(
        self,
        session: HarnessSession,
    ) -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
        self._require_session(session)

        async def _gen() -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
            while True:
                item = await self._event_q.get()
                if item is None:
                    return
                yield item

        return _gen()

    async def close(self, session: HarnessSession) -> None:
        del session
        if self._closed:
            return
        self._closed = True
        await self._close_http()
        self._pending_interactions.clear()
        with contextlib.suppress(asyncio.QueueFull):
            self._event_q.put_nowait(None)

    async def retry_startup(self, error: DomainError) -> tuple[str, ...] | None:
        """Reset a failed pre-session server after an ephemeral-port bind race."""
        if (
            error.code is not ErrorCode.RUNTIME_TIMEOUT
            or self._session is not None
            or self._process is None
            or self._process.returncode is None
        ):
            return None
        await self._close_http()
        self._process = None
        self._base_url = None
        self._port = _allocate_loopback_port()
        self._connected_event.clear()
        return build_opencode_argv(port=self._port)

    async def _close_http(self) -> None:
        if (
            self._sse_task is not None
            and self._sse_task is not asyncio.current_task()
            and not self._sse_task.done()
        ):
            self._sse_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._sse_task
        self._sse_task = None
        if self._client is not None:
            aclose = getattr(self._client, "aclose", None)
            if callable(aclose):
                with contextlib.suppress(Exception):
                    result = aclose()
                    if asyncio.iscoroutine(result):
                        await result
            self._client = None

    async def _ensure_http(self) -> None:
        if self._client is not None:
            return
        if self._port is None:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "OpenCodeAdapter has no port; build_argv/prepare_port must run before start",
            )
        self._base_url = f"http://127.0.0.1:{self._port}"
        if self._http_client_factory is not None:
            self._client = self._http_client_factory(self._base_url)
            return
        try:
            import httpx
        except ImportError as exc:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "httpx (opencode extra) is not installed",
                details={"extra": "opencode"},
            ) from exc
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(connect=5.0, write=5.0, read=None, pool=5.0),
        )

    async def _attach_mcp_servers(self, config: HarnessConfiguration) -> None:
        assert self._client is not None
        for server in config.mcp_servers:
            response = await self._client.post(
                "/mcp",
                json={
                    "name": server.name,
                    "config": {
                        "type": "remote",
                        "url": server.url,
                        "headers": {header.name: header.value for header in server.headers},
                        "oauth": False,
                    },
                },
            )
            self._raise_http(response, "POST /mcp")
            status = _mapping(_mapping(response.json()).get(server.name)).get("status")
            if status != "connected":
                raise DomainError(
                    ErrorCode.PROVIDER_INCOMPATIBLE,
                    f"OpenCode could not connect to MCP server {server.name!r}",
                    details={"server": server.name, "status": status},
                )

    async def _wait_healthy(self) -> None:
        assert self._client is not None
        assert self._release is not None
        last_error: Exception | None = None
        for _ in range(HEALTH_ATTEMPTS):
            if self._process is not None and self._process.returncode is not None:
                raise DomainError(
                    ErrorCode.RUNTIME_TIMEOUT,
                    "opencode process exited before session startup",
                    details={"returncode": self._process.returncode},
                )
            try:
                response = await asyncio.wait_for(
                    self._client.get("/global/health"), timeout=HEALTH_REQUEST_TIMEOUT_SECONDS
                )
                if response.status_code == 200:
                    health = OpenCodeHealth.model_validate(response.json())
                    if not health.healthy:
                        raise DomainError(
                            ErrorCode.PROVIDER_INCOMPATIBLE,
                            "opencode health reported unhealthy",
                        )
                    if health.version != self._release.cli_version:
                        raise DomainError(
                            ErrorCode.PROVIDER_INCOMPATIBLE,
                            "opencode health version mismatch",
                            details={
                                "health_version": health.version,
                                "expected": self._release.cli_version,
                            },
                        )
                    return
            except DomainError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = exc
            await asyncio.sleep(HEALTH_RETRY_INTERVAL_SECONDS)
        raise DomainError(
            ErrorCode.RUNTIME_TIMEOUT,
            "opencode health check timed out waiting for /global/health",
            details={
                "error": (str(last_error) or type(last_error).__name__) if last_error else None
            },
        )

    async def _open_events(self) -> None:
        if self._sse_task is not None and not self._sse_task.done():
            return
        self._connected_event.clear()
        self._sse_task = asyncio.create_task(self._sse_loop(), name="opencode-sse")
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=5.0)
        except TimeoutError as exc:
            raise DomainError(
                ErrorCode.RUNTIME_TIMEOUT,
                "opencode SSE connected event not received",
            ) from exc

    async def _sse_loop(self) -> None:
        assert self._client is not None
        decoder = SseDecoder()
        try:
            async with self._client.stream("GET", "/event") as response:
                self._raise_http(response, "GET /event")
                async for chunk in response.aiter_bytes():
                    for sse in decoder.feed(chunk):
                        await self._dispatch_sse(sse.event, sse.data)
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("opencode SSE disconnected: %s", exc)
        if not self._closed:
            await self._reconnect_resync()

    async def _dispatch_sse(self, event_name: str | None, data: str) -> None:
        if not data:
            if event_name == "server.connected":
                self._connected_event.set()
            return
        try:
            raw_obj = json.loads(data)
        except json.JSONDecodeError as exc:
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                "invalid JSON in SSE data",
            ) from exc
        if not isinstance(raw_obj, dict):
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "SSE data must be an object")
        raw = {str(k): v for k, v in cast(dict[object, object], raw_obj).items()}
        event_type = str(raw.get("type") or event_name or "")
        if event_type == "server.connected":
            self._connected_event.set()
            return
        if event_type in {"permission.asked", "question.asked"}:
            props = raw.get("properties")
            props_map = (
                {str(k): v for k, v in cast(dict[object, object], props).items()}
                if isinstance(props, dict)
                else raw
            )
            session_id = props_map.get("sessionID") or props_map.get("session_id")
            if not isinstance(session_id, str):
                raise DomainError(
                    ErrorCode.PROTOCOL_ERROR,
                    f"{event_type} missing session id",
                )
            if event_type == "permission.asked" and self._yolo:
                await self._handle_permission(props_map)
                return
            if not self._normalizer.accepts_session(session_id):
                return
            if event_type == "question.asked":
                await self._handle_question(props_map)
            else:
                await self._handle_permission(props_map)
            return
        # Normalize envelope: either flat or {type, properties}
        if "properties" not in raw and event_type:
            envelope = {
                "type": event_type,
                "properties": {k: v for k, v in raw.items() if k != "type"},
            }
        else:
            envelope = raw
            if "type" not in envelope:
                envelope = {**envelope, "type": event_type}
        if self._is_success_terminal(envelope):
            await self._reconcile_usage()
        events = self._normalizer.on_server_event(envelope)
        await self._emit_many(events)

    def _is_success_terminal(self, envelope: dict[str, Any]) -> bool:
        if envelope.get("type") not in {"session.status", "session.idle"}:
            return False
        props = envelope.get("properties")
        properties = _mapping(props)
        session_id = properties.get("sessionID") or properties.get("session_id")
        if not isinstance(session_id, str) or not self._normalizer.accepts_terminal_session(
            session_id
        ):
            return False
        status_obj = properties.get("status")
        if isinstance(status_obj, dict):
            status = str(_mapping(cast(object, status_obj)).get("type") or "").lower()
        else:
            status = str(status_obj or ("idle" if envelope.get("type") == "session.idle" else ""))
            status = status.lower()
        return status in {"idle", "completed", "done"}

    async def _reconcile_usage(self) -> None:
        if self._client is None:
            return
        try:
            for session_id, after_message_id in self._normalizer.usage_history_requests():
                response = await self._client.get(f"/session/{session_id}/message")
                self._raise_http(response, "GET /session/{id}/message")
                body = response.json()
                if not isinstance(body, list):
                    raise DomainError(
                        ErrorCode.PROTOCOL_ERROR,
                        "opencode message history must be a list",
                    )
                self._normalizer.on_message_history(
                    session_id,
                    cast(list[object], body),
                    after_message_id=after_message_id,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("opencode usage reconciliation failed: %s", exc)

    async def _handle_permission(self, props: dict[str, Any]) -> None:
        permission_id = str(props.get("permissionID") or props.get("id") or "")
        if not permission_id:
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "permission event missing id")
        if self._yolo:
            assert self._client is not None
            response = await self._client.post(
                f"/permission/{permission_id}/reply",
                json={"reply": "once"},
            )
            self._raise_http(response, "POST /permission/{requestID}/reply")
            return
        interaction_id = uuid4()
        self._pending_interactions[interaction_id] = _PendingPermission(permission_id)
        permission = props.get("permission")
        # Current releases put the tool call's ids under ``tool`` and name what is
        # asked for (``bash``, ``edit``, an MCP tool) in ``permission``.
        tool = props.get("tool")
        tool_name = next((name for name in (tool, permission) if isinstance(name, str)), None)
        events = self._normalizer.on_permission(
            permission_id=permission_id,
            tool=tool_name,
            title=props.get("title") if isinstance(props.get("title"), str) else None,
            interaction_id=interaction_id,
            permission=permission if isinstance(permission, str) else None,
            metadata=_mapping(props.get("metadata")),
        )
        for event in events:
            if isinstance(event, InteractionRequestedPayload):
                await self._event_q.put(
                    HarnessInteractionRequest(
                        payload=event,
                        provider_correlation={"permission_id": permission_id},
                    )
                )
            else:
                await self._event_q.put(event)

    async def _handle_question(self, props: dict[str, Any]) -> None:
        question_id = str(props.get("id") or "")
        if not question_id:
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "question event missing id")
        questions_obj = props.get("questions")
        questions: list[dict[str, Any]] = []
        if isinstance(questions_obj, list):
            for item in cast(list[object], questions_obj):
                if isinstance(item, dict):
                    questions.append(
                        {str(k): v for k, v in cast(dict[object, object], item).items()}
                    )
        interaction_id = uuid4()
        canonical = canonical_questions(questions)
        self._pending_interactions[interaction_id] = _PendingQuestion(question_id, canonical)
        events = self._normalizer.on_question(
            question_id=question_id,
            questions=canonical,
            interaction_id=interaction_id,
        )
        for event in events:
            if isinstance(event, InteractionRequestedPayload):
                await self._event_q.put(
                    HarnessInteractionRequest(
                        payload=event,
                        provider_correlation={"question_id": question_id},
                    )
                )
            else:
                await self._event_q.put(event)

    async def _reconnect_resync(self) -> None:
        """Stub reconnect/resync after SSE drop while process alive."""
        if self._closed or self._client is None or self._session is None:
            return
        if self._process is not None and self._process.returncode is not None:
            events = self._normalizer.on_outcome_unknown("opencode process exited during SSE")
            await self._emit_many(events)
            return
        # Best-effort: reopen events and suppress duplicates via seen offsets.
        with contextlib.suppress(Exception):
            if self._sse_task is asyncio.current_task():
                self._sse_task = None
            await self._open_events()
            if self._session.native_session_id:
                response = await self._client.get(f"/session/{self._session.native_session_id}")
                if response.status_code != 200:
                    events = self._normalizer.on_outcome_unknown(
                        "opencode resync could not prove terminal state"
                    )
                    await self._emit_many(events)

    def _raise_http(self, response: Any, label: str) -> None:
        status = getattr(response, "status_code", None)
        if isinstance(status, int) and status >= 400:
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                f"opencode {label} failed",
                details={"status_code": status},
            )

    async def _emit_many(self, events: list[HarnessEvent]) -> None:
        for event in events:
            await self._event_q.put(event)

    def _require_session(self, session: HarnessSession) -> None:
        if self._session is None:
            raise DomainError(ErrorCode.INVALID_STATE, "adapter has no active session")
        if self._closed:
            raise DomainError(ErrorCode.INVALID_STATE, "adapter is closed")
        if session.conversation_id != self._session.conversation_id:
            raise DomainError(ErrorCode.INVALID_STATE, "session conversation mismatch")

    def _require_advertised_mode(self, config: HarnessConfiguration) -> None:
        """Reject a mode the probe did not list as a primary agent."""
        modes = self._capabilities.modes if self._capabilities is not None else ()
        require_advertised_mode(config.mode, modes)
