"""Codex HarnessAdapter — SDK-managed AsyncCodex per conversation."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any, ClassVar, Literal, Protocol, cast, runtime_checkable
from uuid import UUID, uuid4

from tth_types.adapter import (
    HarnessInteractionRequest,
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
    SteerRequest,
    TurnRequest,
)
from tth_types.enums import ApprovalDecision, ErrorCode, HarnessKind, HarnessSetting
from tth_types.errors import DomainError, unsupported_setting
from tth_types.events import HarnessEvent
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    InteractionAnswer,
    WorkspaceGrant,
)
from tth_types.mcp import codex_mcp_overrides
from tth_types.model_calls import TurnModelCallsReport, TurnModelCallsStatus
from tth_types.turn_failures import PROVIDER_ERROR, PROVIDER_OVERLOADED, provider_failure_code
from tth_types.turn_model import TurnModels

from tth_codex.harness.codex_home import CodexHomeGate
from tth_codex.harness.compatibility import (
    CodexReleaseRecord,
    enforce_published_operation,
)
from tth_codex.harness.normalizer import CodexNormalizer
from tth_codex.harness.permissions import git_workspace_config
from tth_codex.harness.probe import canonical_codex_mode, probe_codex
from tth_codex.harness.rollout import await_turn_model_calls
from tth_codex.harness.schemas import (
    mcp_tool_name,
    parse_codex_notification,
    parse_codex_server_request_params,
)
from tth_codex.shared.sdk import sdk_missing

logger = logging.getLogger(__name__)

ClientFactory = Callable[[], Any]


@runtime_checkable
class ThreadRecords(Protocol):
    """What the broker client keeps of each thread it started or resumed:
    the model the thread reported, and where Codex keeps its rollout.
    AsyncThread is slotted, so the thread cannot carry them."""

    thread_models: dict[str, str]
    thread_paths: dict[str, str]


def _str_keyed(value: object) -> dict[str, Any] | None:
    """``value`` as a str-keyed dict, or ``None`` if it is not a mapping."""
    if not isinstance(value, dict):
        return None
    return {str(k): v for k, v in cast(dict[object, object], value).items()}


def _codex_error_info(info: object) -> tuple[str | None, int | None]:
    """The name of a turn error's ``codexErrorInfo`` and the HTTP status it carries.

    The SDK dumps a plain failure as its name (``serverOverloaded``) and one
    that forwards the provider's HTTP status as that name over the status.
    """
    if isinstance(info, str):
        return info, None
    named = _str_keyed(info)
    if named is None or len(named) != 1:
        return None, None
    ((name, raw_detail),) = named.items()
    detail = _str_keyed(raw_detail) or {}
    status = detail.get("http_status_code", detail.get("httpStatusCode"))
    if isinstance(status, bool) or not isinstance(status, int):
        return name, None
    return name, status


def _stream_failure_code(exc: Exception) -> str:
    """The failed turn's code for a turn whose stream raised ``exc``.

    The SDK names an overloaded server itself. Past that only a JSON-RPC
    error words the provider's reason; the text of any other exception is
    the adapter's own and names no provider failure.
    """
    from openai_codex.errors import JsonRpcError, is_retryable_error

    if is_retryable_error(exc):
        return PROVIDER_OVERLOADED
    if isinstance(exc, JsonRpcError):
        return provider_failure_code(exc.message, detail=exc.data)
    return PROVIDER_ERROR


def _codex_breakdown(token_usage: dict[str, Any], key: str) -> dict[str, Any]:
    """One of the SDK's token breakdowns, in the canonical field names."""
    raw = _str_keyed(token_usage.get(key)) or {}
    return {
        "input_tokens": raw.get("input_tokens"),
        "output_tokens": raw.get("output_tokens"),
        "total_tokens": raw.get("total_tokens"),
        "cached_input_tokens": raw.get("cached_input_tokens"),
    }


def _codex_settings(mode: str | None) -> tuple[Any, Any]:
    """Map finite canonical modes to tested Sandbox values."""
    try:
        from openai_codex import ApprovalMode, Sandbox
    except ImportError as exc:
        raise sdk_missing("codex") from exc
    sandboxes = {
        "read_only": Sandbox.read_only,
        "workspace_write": Sandbox.workspace_write,
        "full_access": Sandbox.full_access,
    }
    canonical = canonical_codex_mode(mode)
    if canonical is None:
        raise unsupported_setting(
            HarnessKind.CODEX,
            HarnessSetting.MODE,
            mode,
            supported=sandboxes,
        )
    sandbox = sandboxes[canonical]
    # ApprovalMode.auto_review pairs on-request with ApprovalsReviewer.auto_review,
    # which hides brokered approvals. BrokerAsyncCodex forces ApprovalsReviewer.user.
    return ApprovalMode.auto_review, sandbox


def _sandbox_wire_value(sandbox: Any) -> Any:
    """Map openai_codex.Sandbox (or wire string) to protocol SandboxMode."""
    from openai_codex.generated.v2_all import SandboxMode

    value = str(getattr(sandbox, "value", sandbox))
    if value in {"full-access", "full_access", "danger-full-access", "danger_full_access"}:
        return SandboxMode.danger_full_access
    return SandboxMode(value)


def _codex_approval_params(*, yolo: bool) -> dict[str, Any]:
    """Map yolo to Codex approval_policy. Sandbox is selected separately."""
    from openai_codex.generated.v2_all import (
        ApprovalsReviewer,
        AskForApproval,
        AskForApprovalValue,
    )

    if yolo:
        return {"approval_policy": AskForApproval(root=AskForApprovalValue.never)}
    return {
        "approval_policy": AskForApproval(root=AskForApprovalValue.on_request),
        "approvals_reviewer": ApprovalsReviewer.user,
    }


def _codex_sandbox_params(
    sandbox: Any, cwd: str | None, grant: WorkspaceGrant | None = None
) -> dict[str, Any]:
    """Blocking; use the Git workspace profile only for workspace-write
    sessions, with what the session's sandbox policy grants."""
    from openai_codex.generated.v2_all import SandboxMode

    mode = _sandbox_wire_value(sandbox) if sandbox is not None else None
    if mode is SandboxMode.workspace_write and cwd is not None:
        config = git_workspace_config(cwd, grant)
        if config is not None:
            # An explicit legacy sandbox mode would override permission profiles.
            return {"config": config}
    return {"sandbox": mode}


def _build_broker_async_codex(
    approval_handler: Callable[[str, dict[str, Any] | None], dict[str, Any]] | None,
    *,
    yolo: bool = False,
    config_overrides: tuple[str, ...] = (),
) -> Any:
    """Build AsyncCodex with public CodexClient and brokered or yolo approvals."""
    from openai_codex import AsyncCodex, AsyncThread, CodexConfig
    from openai_codex.async_client import AsyncCodexClient
    from openai_codex.client import CodexClient
    from openai_codex.generated.v2_all import (
        ThreadResumeParams,
        ThreadResumeResponse,
        ThreadStartParams,
        ThreadStartResponse,
    )

    async def _thread_params(kwargs: dict[str, Any]) -> dict[str, Any]:
        """What starting and resuming a thread both send."""
        cwd = kwargs.get("cwd")
        # Without a grant, Git is asked where the working directory's
        # repository keeps its state; that must not block the event loop.
        sandbox = await asyncio.to_thread(
            _codex_sandbox_params, kwargs.get("sandbox"), cwd, kwargs.get("workspace_grant")
        )
        return {
            **_codex_approval_params(yolo=yolo),
            **sandbox,
            "cwd": cwd,
            "model": kwargs.get("model"),
            "service_tier": kwargs.get("service_tier"),
        }

    class BrokerAsyncCodexClient(AsyncCodexClient):
        def __init__(self, config: Any = None) -> None:
            # Public CodexClient accepts approval_handler; AsyncCodexClient does not forward it.
            self._sync = CodexClient(config=config, approval_handler=approval_handler)

    class BrokerAsyncCodex(AsyncCodex):
        def __init__(self, config: Any = None) -> None:
            self._client = BrokerAsyncCodexClient(config=config)
            self._init = None
            self._initialized = False
            self._init_lock = asyncio.Lock()
            # ThreadRecords.
            self.thread_models: dict[str, str] = {}
            self.thread_paths: dict[str, str] = {}

        def _remember(
            self, thread_id: str, opened: ThreadStartResponse | ThreadResumeResponse
        ) -> None:
            self.thread_models[thread_id] = opened.model
            if opened.thread.path:
                self.thread_paths[thread_id] = opened.thread.path

        async def thread_start(self, **kwargs: Any) -> Any:
            await self._ensure_initialized()
            params = ThreadStartParams(**await _thread_params(kwargs))
            started = await self._client.thread_start(params)
            self._remember(started.thread.id, started)
            return AsyncThread(self, started.thread.id)

        async def thread_resume(self, thread_id: str, **kwargs: Any) -> Any:
            await self._ensure_initialized()
            params = ThreadResumeParams(thread_id=thread_id, **await _thread_params(kwargs))
            resumed = await self._client.thread_resume(thread_id, params)
            self._remember(thread_id, resumed)
            return AsyncThread(self, thread_id)

    return BrokerAsyncCodex(
        CodexConfig(
            config_overrides=(
                "features.default_mode_request_user_input=true",
                *config_overrides,
            )
        )
    )


class CodexAdapter:
    """SDK-managed Codex adapter. One instance per conversation runtime.

    Every Codex process this adapter starts, for its probe or its session,
    passes through ``home_gate``. The split shares one gate across adapters;
    the default gate covers only this adapter.
    """

    kind: HarnessKind = HarnessKind.CODEX
    sdk_managed: ClassVar[Literal[True]] = True

    def __init__(
        self,
        *,
        client_factory: ClientFactory | None = None,
        home_gate: CodexHomeGate | None = None,
    ) -> None:
        self._client_factory = client_factory
        self._home_gate = home_gate or CodexHomeGate()
        self._client: Any | None = None
        self._thread: Any | None = None
        self._turn_handle: Any | None = None
        self._stream_task: asyncio.Task[None] | None = None
        self._normalizer = CodexNormalizer()
        self._release: CodexReleaseRecord | None = None
        self._capabilities: HarnessCapabilities | None = None
        self._session: HarnessSession | None = None
        # The tier the thread runs on (Codex keeps it for every turn).
        self._service_tier: str | None = None
        self._event_q: asyncio.Queue[HarnessEvent | HarnessInteractionRequest | None] = (
            asyncio.Queue()
        )
        self._pending_interactions: dict[UUID, asyncio.Future[InteractionAnswer]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False
        # Codex keeps a turn's model for later turns, so a per-turn override
        # is undone by naming the thread's own model on the next turn. Codex
        # takes a model only with a turn, so an override the last turn before
        # the runtime ended stays on the thread and a resume takes it as the
        # thread's own model.
        self._models = TurnModels("codex")
        # Codex's own id of each turn this adapter submitted, by TTH turn id.
        self._native_turns: dict[UUID, str] = {}
        # Applied to the model calls read back, as to everything streamed.
        self._redaction_patterns: tuple[str, ...] = ()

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

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        async with self._home_gate.start():
            caps, release = await probe_codex(config)
        # Reject an unsupported mode at probe, not only at start/resume.
        _codex_settings(config.mode)
        self._capabilities = caps
        self._release = release
        return caps

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        if self._release is None:
            raise DomainError(ErrorCode.INVALID_STATE, "codex adapter must be probed before start")
        enforce_published_operation(self._release, mode="create")
        await self._ensure_client(request.configuration)
        assert self._client is not None
        cwd = request.launch.working_directory or request.configuration.working_directory
        approval_mode, sandbox = _codex_settings(request.configuration.mode)
        self._service_tier = request.configuration.service_tier
        thread = await self._client.thread_start(
            cwd=cwd,
            workspace_grant=request.workspace_grant,
            model=request.configuration.model,
            service_tier=request.configuration.service_tier,
            sandbox=sandbox,
            approval_mode=approval_mode,
        )
        thread_id = str(getattr(thread, "id", "") or "")
        if not thread_id:
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "codex thread_start missing id")
        self._thread = thread
        self._normalizer.set_session(thread_id, resync=False)
        self._models.opened(
            configured=request.configuration.model,
            reported=self._reported_model(thread_id),
        )
        session = HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.CODEX,
            native_session_id=thread_id,
            model=request.configuration.model,
            mode=request.configuration.mode,
            effort=request.configuration.effort,
            session_model=self._models.session_model,
        )
        self._session = session
        return session

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        if self._release is None:
            raise DomainError(ErrorCode.INVALID_STATE, "codex adapter must be probed before resume")
        enforce_published_operation(self._release, mode="resume")
        await self._ensure_client(request.configuration)
        assert self._client is not None
        cwd = request.launch.working_directory or request.configuration.working_directory
        approval_mode, sandbox = _codex_settings(request.configuration.mode)
        self._normalizer.set_session(request.native_session_id, resync=True)
        # The thread resumes on the model the proxy recorded, switching back
        # from an override the previous runtime left in place. One Codex refuses
        # (retired since, say) would fail every turn, so the thread resumes on
        # the configured model instead and the resume records what it reports.
        from openai_codex.errors import JsonRpcError

        recorded = request.session_model
        self._service_tier = request.configuration.service_tier
        if recorded and self._offers_tier(recorded) is False:
            # The proxy checked the tier against the configured model only.
            logger.warning(
                "codex session model %s does not offer service tier %s; resuming on the "
                "configured model",
                recorded,
                self._service_tier,
            )
            recorded = None
        try:
            thread = await self._client.thread_resume(
                request.native_session_id,
                cwd=cwd,
                workspace_grant=request.workspace_grant,
                model=recorded or request.configuration.model,
                service_tier=request.configuration.service_tier,
                sandbox=sandbox,
                approval_mode=approval_mode,
            )
        except JsonRpcError:
            if not recorded:
                raise
            logger.warning("codex refused the recorded session model %s", recorded)
            recorded = None
            thread = await self._client.thread_resume(
                request.native_session_id,
                cwd=cwd,
                workspace_grant=request.workspace_grant,
                model=request.configuration.model,
                service_tier=request.configuration.service_tier,
                sandbox=sandbox,
                approval_mode=approval_mode,
            )
        thread_id = str(getattr(thread, "id", "") or request.native_session_id)
        if thread_id != request.native_session_id:
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                "codex resume returned mismatched thread id",
                details={"expected": request.native_session_id, "got": thread_id},
            )
        self._thread = thread
        self._normalizer.set_session(thread_id, resync=False)
        self._models.opened(
            configured=request.configuration.model,
            reported=self._reported_model(thread_id),
            recorded=recorded,
        )
        session = HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.CODEX,
            native_session_id=thread_id,
            model=request.configuration.model,
            mode=request.configuration.mode,
            effort=request.configuration.effort,
            session_model=self._models.session_model,
        )
        self._session = session
        return session

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        self._require_session(session)
        if self._thread is None:
            raise DomainError(ErrorCode.INVALID_STATE, "codex thread not started")
        if self._stream_task is not None and not self._stream_task.done():
            raise DomainError(ErrorCode.INVALID_STATE, "codex turn already active")
        if request.model and self._offers_tier(request.model) is False:
            # The thread's tier applies to every turn; Codex would refuse the
            # turn mid-flight.
            raise unsupported_setting(
                HarnessKind.CODEX,
                HarnessSetting.SERVICE_TIER,
                self._service_tier,
                supported=self._model_tiers(request.model) or (),
                model=request.model,
            )
        turn_options: dict[str, Any] = {}
        model = self._models.target(request.model)
        if model is not None:
            turn_options["model"] = model
        self._normalizer.begin_turn(request.turn_id)
        if session.effort:
            from openai_codex.types import ReasoningEffort

            turn_options["effort"] = ReasoningEffort(session.effort)
        handle = await self._thread.turn(request.prompt, **turn_options)
        native_turn_id = getattr(handle, "id", None)
        if isinstance(native_turn_id, str) and native_turn_id:
            self._native_turns[request.turn_id] = native_turn_id
        if model is not None:
            self._models.applied(model)
        self._turn_handle = handle
        self._stream_task = asyncio.create_task(
            self._consume_stream(handle),
            name=f"codex-stream-{request.turn_id}",
        )

    async def turn_model_calls(
        self, session: HarnessSession, turn_id: UUID
    ) -> TurnModelCallsReport:
        """What Codex sent its model on each call of an ended turn, read from
        the thread's rollout file (``ModelCallReader``)."""
        native_turn_id = self._native_turns.get(turn_id)
        thread_id = session.native_session_id
        if native_turn_id is None or not thread_id:
            return TurnModelCallsReport(
                status=TurnModelCallsStatus.UNAVAILABLE,
                reason="The turn is not one this Codex session ran.",
            )
        records = self._thread_records()
        return await await_turn_model_calls(
            thread_id=thread_id,
            native_turn_id=native_turn_id,
            turn_id=turn_id,
            reported_path=records.thread_paths.get(thread_id) if records else None,
            redaction_patterns=self._redaction_patterns,
        )

    def _thread_records(self) -> ThreadRecords | None:
        client = self._client
        return client if isinstance(client, ThreadRecords) else None

    def _offers_tier(self, model: str) -> bool | None:
        """Whether ``model`` offers the thread's tier; None when no tier is set
        or the probe did not list the model."""
        tiers = self._model_tiers(model)
        if self._service_tier is None or tiers is None:
            return None
        return self._service_tier in tiers

    def _model_tiers(self, model: str) -> tuple[str, ...] | None:
        """The tiers ``model`` offers; None when the probe did not list it."""
        caps = self._capabilities
        info = next((item for item in caps.models if item.id == model), None) if caps else None
        if caps is None or info is None:
            return None
        tiers = info.service_tiers if info.service_tiers is not None else caps.service_tiers
        return tuple(tier.id for tier in tiers)

    def _reported_model(self, thread_id: str) -> str | None:
        # What the thread reports is what it runs; switching back names that id.
        records = self._thread_records()
        return (records.thread_models.get(thread_id) or None) if records else None

    async def steer(self, session: HarnessSession, request: SteerRequest) -> bool:
        self._require_session(session)
        if self._release is None or not self._release.capabilities.supports_steer:
            return False
        enforce_published_operation(self._release, mode="steer")
        if self._turn_handle is None:
            return False
        try:
            await self._turn_handle.steer(request.prompt)
        except Exception as exc:  # noqa: BLE001
            # Explicit unsupported/not-active → queue; other failures propagate.
            message = str(exc).lower()
            if "not active" in message or "unsupported" in message:
                return False
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                f"codex steer failed: {exc}",
            ) from exc
        return True

    async def interrupt(self, session: HarnessSession) -> None:
        self._require_session(session)
        if self._release is not None and self._release.capabilities.supports_interrupt:
            enforce_published_operation(self._release, mode="interrupt")
        for interaction_id, future in list(self._pending_interactions.items()):
            if not future.done():
                future.set_result(
                    InteractionAnswer(
                        interaction_id=interaction_id,
                        decision=ApprovalDecision.CANCEL,
                    )
                )
            del self._pending_interactions[interaction_id]
        if self._turn_handle is not None:
            with contextlib.suppress(Exception):
                await self._turn_handle.interrupt()

    async def answer_interaction(
        self,
        session: HarnessSession,
        answer: InteractionAnswer,
    ) -> None:
        self._require_session(session)
        pending = self._pending_interactions.get(answer.interaction_id)
        if pending is None:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "no pending interaction for answer",
                details={"interaction_id": str(answer.interaction_id)},
            )
        del self._pending_interactions[answer.interaction_id]
        if not pending.done():
            pending.set_result(answer)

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
        if self._closed:
            return
        self._closed = True
        if (
            self._stream_task is not None
            and self._stream_task is not asyncio.current_task()
            and not self._stream_task.done()
        ):
            self._stream_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._stream_task
        self._stream_task = None
        self._turn_handle = None
        self._thread = None
        for interaction_id, future in self._pending_interactions.items():
            if not future.done():
                future.set_result(
                    InteractionAnswer(
                        interaction_id=interaction_id,
                        decision=ApprovalDecision.CANCEL,
                    )
                )
        self._pending_interactions.clear()
        if self._client is not None:
            close = getattr(self._client, "close", None)
            aexit = getattr(self._client, "__aexit__", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    result = close()
                    if asyncio.iscoroutine(result):
                        await result
            elif callable(aexit):
                with contextlib.suppress(Exception):
                    result = aexit(None, None, None)
                    if asyncio.iscoroutine(result):
                        await result
            self._client = None
        with contextlib.suppress(asyncio.QueueFull):
            self._event_q.put_nowait(None)

    async def _ensure_client(self, configuration: HarnessConfiguration | None = None) -> None:
        # The client is built once per adapter, so the first configuration's
        # yolo flag and MCP overrides win. An adapter serves a single session
        # whose configuration is fixed, so later calls never carry a different one.
        if self._client is not None:
            return
        yolo = configuration.yolo if configuration is not None else False
        config_overrides = codex_mcp_overrides(configuration) if configuration is not None else ()
        self._loop = asyncio.get_running_loop()
        async with self._home_gate.start():
            self._client = await self._open_client(yolo=yolo, config_overrides=config_overrides)

    async def _open_client(self, *, yolo: bool, config_overrides: tuple[str, ...]) -> Any:
        """Build the Codex client and start its process."""
        if self._client_factory is not None:
            client = self._client_factory()
        else:
            try:
                client = _build_broker_async_codex(
                    self._approval_handler,
                    yolo=yolo,
                    config_overrides=config_overrides,
                )
            except ImportError as exc:
                raise sdk_missing("codex") from exc
        aenter = getattr(client, "__aenter__", None)
        if callable(aenter):
            entered = aenter()
            if asyncio.iscoroutine(entered):
                client = await entered
        else:
            start = getattr(client, "start", None)
            if callable(start):
                started = start()
                if asyncio.iscoroutine(started):
                    await started
        return client

    def _approval_handler(
        self,
        method: str,
        params: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Broker a blocking Codex server request through the interaction API."""
        loop = self._loop
        if loop is None or loop.is_closed():
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "codex approval handler has no event loop",
            )
        bridge: concurrent.futures.Future[dict[str, Any]] = concurrent.futures.Future()

        async def _emit_and_wait() -> dict[str, Any]:
            try:
                parsed = parse_codex_server_request_params(method, params)
            except Exception as exc:
                raise DomainError(
                    ErrorCode.UNSUPPORTED_NATIVE_EVENT,
                    f"unsupported codex server request: {exc}",
                ) from exc
            interaction_id = uuid4()
            future: asyncio.Future[InteractionAnswer] = asyncio.get_running_loop().create_future()
            self._pending_interactions[interaction_id] = future
            correlation: dict[str, str] = {"method": method}
            item_id = getattr(parsed, "item_id", None)
            if item_id is not None:
                correlation["item_id"] = str(item_id)
            await self._event_q.put(
                HarnessInteractionRequest(
                    payload=self._normalizer.on_server_request(
                        parsed, interaction_id=interaction_id
                    ),
                    provider_correlation=correlation,
                )
            )
            answer = await future
            return parsed.to_native_result(answer)

        def _done(task: concurrent.futures.Future[dict[str, Any]]) -> None:
            if bridge.done():
                return
            try:
                bridge.set_result(task.result())
            except Exception as exc:  # noqa: BLE001
                bridge.set_exception(exc)

        asyncio.run_coroutine_threadsafe(_emit_and_wait(), loop).add_done_callback(_done)
        return bridge.result()

    async def _consume_stream(self, handle: Any) -> None:
        try:
            stream = handle.stream()
            async for event in stream:
                await self._handle_native_event(event)
        except asyncio.CancelledError:
            return
        except DomainError as exc:
            logger.warning("codex stream rejected: %s", exc.message)
            await self._emit_many(
                self._normalizer.fail_active_turn(
                    error_code=exc.code.value,
                    message=exc.message,
                )
            )
            await self._event_q.put(None)
        except Exception as exc:  # noqa: BLE001
            logger.exception("codex stream failed")
            await self._emit_many(
                self._normalizer.fail_active_turn(
                    error_code=_stream_failure_code(exc),
                    message=str(exc),
                )
            )
        finally:
            self._turn_handle = None

    async def _handle_native_event(self, event: Any) -> None:
        raw = self._coerce_notification(event)
        if raw is None:
            return
        try:
            parsed = parse_codex_notification(raw)
        except Exception as exc:
            raise DomainError(
                ErrorCode.UNSUPPORTED_NATIVE_EVENT,
                f"unsupported codex notification: {exc}",
            ) from exc
        events = self._normalizer.on_notification(parsed)
        await self._emit_many(events)

    def _coerce_notification(self, event: Any) -> dict[str, Any] | None:
        as_mapping = _str_keyed(event)
        if as_mapping is not None:
            return as_mapping
        method = getattr(event, "method", None)
        payload = getattr(event, "payload", None)
        payload_dump: dict[str, Any] | None = None
        if payload is not None and hasattr(payload, "model_dump"):
            payload_dump = _str_keyed(payload.model_dump(mode="json"))
        if method == "error" and payload_dump is not None:
            error = _str_keyed(payload_dump.get("error")) or {}
            return {
                "method": "error",
                "thread_id": str(payload_dump.get("thread_id") or ""),
                "turn_id": str(payload_dump.get("turn_id") or ""),
                "message": str(error.get("message") or ""),
                "will_retry": bool(payload_dump.get("will_retry")),
            }
        if method in {"turn/started", "turn/completed"} and payload_dump is not None:
            turn = _str_keyed(payload_dump.get("turn")) or {}
            if method == "turn/started":
                return {
                    "method": "turnStarted",
                    "thread_id": str(payload_dump.get("thread_id") or ""),
                    "turn_id": str(turn.get("id") or ""),
                }
            error = _str_keyed(turn.get("error")) or {}
            error_info, error_http_status = _codex_error_info(error.get("codex_error_info"))
            return {
                "method": "turnCompleted",
                "thread_id": str(payload_dump.get("thread_id") or ""),
                "turn_id": str(turn.get("id") or ""),
                "status": str(turn.get("status") or "completed"),
                "final_response": turn.get("final_response"),
                "error_message": error.get("message"),
                "error_info": error_info,
                "error_http_status": error_http_status,
            }
        if method == "thread/tokenUsage/updated" and payload_dump is not None:
            token_usage = _str_keyed(payload_dump.get("token_usage")) or {}
            # ``last`` is what the thread's most recent request spent and
            # ``total`` what the thread has spent since it opened. The turn's
            # own total is a difference of two ``total`` readings, which a
            # dropped or replayed notification cannot distort.
            return {
                "method": "tokenUsageUpdated",
                "thread_id": str(payload_dump.get("thread_id") or ""),
                "turn_id": str(payload_dump.get("turn_id") or ""),
                "usage": _codex_breakdown(token_usage, "last"),
                "thread_total": _codex_breakdown(token_usage, "total"),
            }
        if method == "item/agentMessage/delta" and payload_dump is not None:
            return {
                "method": "agentMessageDelta",
                "thread_id": str(payload_dump.get("thread_id") or ""),
                "turn_id": str(payload_dump.get("turn_id") or ""),
                "item_id": str(payload_dump.get("item_id") or ""),
                "delta": str(payload_dump.get("delta") or ""),
            }
        if (
            method
            in {
                "item/reasoning/summaryTextDelta",
                "item/reasoning/textDelta",
            }
            and payload_dump is not None
        ):
            return {
                "method": "reasoningDelta",
                "thread_id": str(payload_dump.get("thread_id") or ""),
                "turn_id": str(payload_dump.get("turn_id") or ""),
                "item_id": str(payload_dump.get("item_id") or ""),
                "delta": str(payload_dump.get("delta") or ""),
            }
        if method in {"item/started", "item/completed"} and payload_dump is not None:
            item = _str_keyed(payload_dump.get("item")) or {}
            native_type = str(item.get("type") or "")
            item_type = {
                "commandExecution": "command",
                "fileChange": "file",
                "mcpToolCall": "tool",
                "dynamicToolCall": "tool",
            }.get(native_type, native_type)
            raw: dict[str, Any] = {
                "method": "itemStarted" if method == "item/started" else "itemCompleted",
                "thread_id": str(payload_dump.get("thread_id") or ""),
                "turn_id": str(payload_dump.get("turn_id") or ""),
                "item_id": str(item.get("id") or ""),
                "item_type": item_type,
            }
            if method == "item/started":
                tool = item.get("tool")
                if native_type == "mcpToolCall" and tool:
                    # Name the call as its approval is named, so consumers
                    # can pair the two and apply one MCP policy.
                    tool = mcp_tool_name(str(item.get("server") or ""), str(tool))
                raw["title"] = tool
                raw["command"] = item.get("command")
            else:
                raw["status"] = item.get("status")
            return raw
        if isinstance(method, str) and "/" in method:
            # SDK emits many advisory notifications; ignore ones outside the turn model.
            logger.debug("ignoring codex notification method=%s", method)
            return None
        # Fake SDK path: plain objects with model_dump / __dict__.
        if hasattr(event, "model_dump"):
            dumped = _str_keyed(event.model_dump())
            if dumped is not None:
                return dumped
        data = _str_keyed(getattr(event, "__dict__", None))
        if data is not None and "method" in data:
            return data
        raise DomainError(
            ErrorCode.UNSUPPORTED_NATIVE_EVENT,
            "unrecognized codex notification shape",
            details={"type": type(event).__name__},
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
