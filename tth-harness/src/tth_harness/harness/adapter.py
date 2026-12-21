"""``HarnessAdapter`` implementation for ``tth-harness``."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

import httpx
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
from tth_types.events import (
    HarnessEvent,
    InteractionRequestedPayload,
)
from tth_types.harness import (
    ApprovalRequestPayload,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessModeInfo,
    HarnessModelInfo,
    HarnessProviderInfo,
    InteractionAnswer,
    StructuredQuestionPayload,
    WorkspaceGrant,
)

from tth_harness.agent.loop import repair_transcript, run_turn
from tth_harness.agent.mcp_bridge import McpBridge
from tth_harness.agent.session_store import load_session, save_session
from tth_harness.agent.tools import ToolExecutor
from tth_harness.harness.compatibility import load_harness_compatibility
from tth_harness.providers.base import ChatMessage, ModelProvider
from tth_harness.providers.registry import (
    build_provider,
    fetch_configured_providers,
    provider_gateway_url,
    split_provider_model,
)
from tth_harness.shared.effort import validate_effort
from tth_harness.shared.questions import canonical_answer_values

HARNESS_MODES: tuple[HarnessModeInfo, ...] = (
    HarnessModeInfo(id="code", label="Code (tools)"),
    HarnessModeInfo(id="model", label="Model (text only)"),
)
_VALID_MODES = frozenset({"default", "code", "model"})


def normalize_mode(mode: str | None) -> str:
    if mode is None or not mode.strip() or mode.strip() == "default":
        return "code"
    cleaned = mode.strip()
    if cleaned not in _VALID_MODES:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            f"tth-harness does not support mode {mode!r}.",
            details={"mode": mode, "supported_modes": ["code", "model"]},
        )
    return cleaned


@dataclass(frozen=True, slots=True)
class _PendingInteraction:
    payload: InteractionRequestedPayload
    future: asyncio.Future[InteractionAnswer]


def _validate_interaction_answer(
    payload: InteractionRequestedPayload,
    answer: InteractionAnswer,
) -> None:
    """Validate ``answer`` against ``payload`` before resolving the pending waiter."""
    request = payload.request
    if isinstance(request, ApprovalRequestPayload):
        allowed = set(request.available_decisions) | {ApprovalDecision.CANCEL}
        if answer.decision is None or answer.decision not in allowed:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "Approval interaction requires a supported decision.",
                details={"interaction_id": str(answer.interaction_id)},
            )
    elif isinstance(request, StructuredQuestionPayload):
        if answer.decision is ApprovalDecision.CANCEL and answer.answers is None:
            return
        canonical_answer_values(answer, request.questions)


@dataclass
class _ActiveSession:
    session: HarnessSession
    configuration: HarnessConfiguration
    mode: str
    working_directory: Path
    workspace_grant: WorkspaceGrant | None
    messages: list[ChatMessage]
    client: httpx.AsyncClient
    mcp_bridge: McpBridge | None
    tool_executor: ToolExecutor | None
    queue: asyncio.Queue[HarnessEvent | HarnessInteractionRequest | None] = field(
        default_factory=asyncio.Queue
    )
    steer_queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    pending_interactions: dict[UUID, _PendingInteraction] = field(default_factory=dict)
    turn_task: asyncio.Task[None] | None = None
    closed: bool = False


class TthHarnessAdapter:
    """In-process multi-provider coding-agent and model harness adapter."""

    kind: HarnessKind = HarnessKind.HARNESS

    def __init__(
        self,
        *,
        gateway_base: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._gateway_base = gateway_base
        self._transport = transport
        self._sessions: dict[UUID, _ActiveSession] = {}
        self._cached_default_model: str | None = None
        self._redaction_patterns: tuple[str, ...] = ()

    def set_redaction_patterns(self, patterns: Sequence[str]) -> None:
        self._redaction_patterns = tuple(patterns)

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self._transport,
            # Talk directly to the gateway/relay without picking up HTTPS_PROXY.
            trust_env=False,
            timeout=httpx.Timeout(connect=10.0, read=900.0, write=60.0, pool=10.0),
        )

    def _base_url(self) -> str:
        return (self._gateway_base or provider_gateway_url()).rstrip("/")

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        normalize_mode(config.mode)
        compatibility = load_harness_compatibility()
        async with self._new_client() as client:
            providers = await fetch_configured_providers(client, gateway_base=self._base_url())
            discovered_lists = await asyncio.gather(
                *(provider.discover_models(client) for provider in providers)
            )

        provider_infos: list[HarnessProviderInfo] = []
        models: list[HarnessModelInfo] = []
        for provider, provider_models in zip(providers, discovered_lists, strict=True):
            provider_infos.append(HarnessProviderInfo(id=provider.id, label=provider.label))
            models.extend(provider_models)

        if models:
            self._cached_default_model = models[0].id

        capabilities = compatibility.to_capabilities(
            models=tuple(models),
            providers=tuple(provider_infos),
            modes=HARNESS_MODES,
        )
        validate_effort(config, capabilities)
        return capabilities

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        mode = normalize_mode(request.configuration.mode)
        native_session_id = uuid4().hex
        session_model = request.configuration.model or self._default_model_from_launch(
            request.launch.capabilities
        )
        return await self._open_session(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            configuration=request.configuration,
            workspace_grant=request.workspace_grant,
            native_session_id=native_session_id,
            mode=mode,
            session_model=session_model,
            messages=[],
        )

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        mode = normalize_mode(request.configuration.mode)
        stored = load_session(request.native_session_id)
        messages: list[ChatMessage] = list(stored.messages) if stored is not None else []
        if messages:
            repair_transcript(messages, closing_note="Previous turn ended unexpectedly.")
        session_model = (
            request.session_model
            or (stored.model if stored is not None else None)
            or request.configuration.model
            or self._default_model_from_launch(request.launch.capabilities)
        )
        return await self._open_session(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            configuration=request.configuration,
            workspace_grant=request.workspace_grant,
            native_session_id=request.native_session_id,
            mode=mode,
            session_model=session_model,
            messages=messages,
        )

    async def _open_session(
        self,
        *,
        conversation_id: UUID,
        binding_id: UUID,
        configuration: HarnessConfiguration,
        workspace_grant: WorkspaceGrant | None,
        native_session_id: str,
        mode: str,
        session_model: str | None,
        messages: list[ChatMessage],
    ) -> HarnessSession:
        workdir = Path(configuration.working_directory).resolve()
        session = HarnessSession(
            conversation_id=conversation_id,
            binding_id=binding_id,
            kind=HarnessKind.HARNESS,
            native_session_id=native_session_id,
            model=configuration.model or session_model,
            mode=mode,
            effort=configuration.effort,
            session_model=session_model,
        )
        client = self._new_client()
        mcp_bridge: McpBridge | None = None
        try:
            if mode == "code" and configuration.mcp_servers:
                mcp_bridge = McpBridge(configuration.mcp_servers)
                await mcp_bridge.initialize(client)
        except BaseException:
            await client.aclose()
            raise

        active = _ActiveSession(
            session=session,
            configuration=configuration,
            mode=mode,
            working_directory=workdir,
            workspace_grant=workspace_grant,
            messages=messages,
            client=client,
            mcp_bridge=mcp_bridge,
            tool_executor=None,
        )

        async def request_interaction(
            payload: InteractionRequestedPayload,
        ) -> InteractionAnswer:
            loop = asyncio.get_running_loop()
            future: asyncio.Future[InteractionAnswer] = loop.create_future()
            active.pending_interactions[payload.interaction_id] = _PendingInteraction(
                payload=payload,
                future=future,
            )
            active.queue.put_nowait(HarnessInteractionRequest(payload=payload))
            try:
                return await future
            finally:
                active.pending_interactions.pop(payload.interaction_id, None)

        if mode == "code":
            active.tool_executor = ToolExecutor(
                working_directory=workdir,
                workspace_grant=workspace_grant,
                yolo=configuration.yolo,
                request_interaction=request_interaction,
            )

        self._sessions[binding_id] = active
        save_session(native_session_id, model=session_model, mode=mode, messages=messages)
        return session

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        active = self._require_session(session.binding_id)
        if active.turn_task is not None and not active.turn_task.done():
            raise DomainError(ErrorCode.CONVERSATION_BUSY, "A turn is already running.")

        chosen_model = (
            request.model
            or active.configuration.model
            or active.session.session_model
            or self._cached_default_model
        )
        if not chosen_model:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "No model is selected and no provider models are available. Configure a provider "
                "(such as llama.cpp or a cloud API key) in Settings first.",
            )

        provider, raw_model = self._resolve_provider(chosen_model)
        native_id = active.session.native_session_id or uuid4().hex

        def emit(event: HarnessEvent) -> None:
            if not active.closed:
                active.queue.put_nowait(event)

        def on_save() -> None:
            save_session(
                native_id,
                model=chosen_model,
                mode=active.mode,
                messages=active.messages,
            )

        active.steer_queue = asyncio.Queue()
        active.turn_task = asyncio.create_task(
            run_turn(
                client=active.client,
                provider=provider,
                raw_model=raw_model,
                mode=active.mode,
                effort=active.configuration.effort,
                service_tier=active.configuration.service_tier,
                turn_id=request.turn_id,
                prompt=request.prompt,
                messages=active.messages,
                working_directory=active.working_directory,
                tool_executor=active.tool_executor,
                mcp_bridge=active.mcp_bridge,
                steer_queue=active.steer_queue,
                emit=emit,
                on_save=on_save,
                redaction_patterns=self._redaction_patterns,
            )
        )

    async def steer(self, session: HarnessSession, request: SteerRequest) -> bool:
        active = self._require_session(session.binding_id)
        if active.mode != "code" or active.turn_task is None or active.turn_task.done():
            return False
        active.steer_queue.put_nowait(request.prompt)
        return True

    async def interrupt(self, session: HarnessSession) -> None:
        active = self._sessions.get(session.binding_id)
        if active is None:
            return
        if active.tool_executor is not None:
            active.tool_executor.terminate_processes()
        for pending in list(active.pending_interactions.values()):
            if not pending.future.done():
                pending.future.cancel()
        if active.turn_task is not None and not active.turn_task.done():
            active.turn_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await active.turn_task

    async def answer_interaction(self, session: HarnessSession, answer: InteractionAnswer) -> None:
        active = self._require_session(session.binding_id)
        pending = active.pending_interactions.get(answer.interaction_id)
        if pending is None or pending.future.done():
            raise DomainError(
                ErrorCode.INTERACTION_ALREADY_RESOLVED,
                "The interaction is no longer pending.",
            )
        _validate_interaction_answer(pending.payload, answer)
        pending.future.set_result(answer)

    async def events(
        self, session: HarnessSession
    ) -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
        active = self._require_session(session.binding_id)
        while True:
            item = await active.queue.get()
            if item is None:
                break
            yield item

    async def close(self, session: HarnessSession) -> None:
        active = self._sessions.pop(session.binding_id, None)
        if active is None:
            return
        active.closed = True
        if active.tool_executor is not None:
            active.tool_executor.terminate_processes()
        for pending in list(active.pending_interactions.values()):
            if not pending.future.done():
                pending.future.cancel()
        if active.turn_task is not None and not active.turn_task.done():
            active.turn_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await active.turn_task
        await active.client.aclose()
        active.queue.put_nowait(None)

    def _require_session(self, binding_id: UUID) -> _ActiveSession:
        active = self._sessions.get(binding_id)
        if active is None:
            raise DomainError(ErrorCode.INVALID_STATE, f"Session {binding_id} is not active.")
        return active

    def _resolve_provider(self, model: str) -> tuple[ModelProvider, str]:
        provider_id, raw_model = split_provider_model(model)
        provider = build_provider(provider_id, self._base_url())
        if provider is None:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                f"Unsupported tth-harness provider {provider_id!r}.",
                details={"provider": provider_id},
            )
        return provider, raw_model

    def _default_model_from_launch(self, capabilities: HarnessCapabilities) -> str | None:
        if capabilities.models:
            return capabilities.models[0].id
        return self._cached_default_model
