"""Official async HTTP client for the talktoharnesses Django API surface."""

from __future__ import annotations

import asyncio
import logging
import math
import ssl
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Mapping,
    Sequence,
)
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, TypeAlias, TypeVar
from urllib.parse import quote, urlparse
from uuid import UUID, uuid4

from pydantic import BaseModel, TypeAdapter
from tth_types.credentials import CredentialStatus
from tth_types.logins import LoginAnswer, LoginFlow, LoginOutput, StartLogin
from tth_types.model_calls import ModelCallSections, TurnModelCalls
from tth_types.providers import HarnessProviderConfigUpdate, HarnessProviderStatus
from tth_types.sandbox import SandboxPolicyRevision, SandboxStatus, SaveSandboxPolicy

from talktoharnesses import __version__
from talktoharnesses._sse import SseDecoder
from talktoharnesses.domain.enums import ApprovalDecision, ErrorCode, HarnessKind, TurnStatus
from talktoharnesses.domain.events import (
    ConversationEvent,
    ConversationMetadataChangedPayload,
    conversation_event_adapter,
)
from talktoharnesses.domain.models import (
    ActivityProjection,
    ApprovalRuleInput,
    ApprovalRuleProjection,
    CommandProjection,
    ConversationSearchHit,
    ConversationShell,
    ConversationSnapshot,
    ErrorProjection,
    HarnessConfiguration,
    HarnessModeInfo,
    HarnessModelInfo,
    HarnessProbeProjection,
    HarnessProjection,
    InteractionAuditProjection,
    InteractionProjection,
    InteractionResolutionInput,
    MessageProjection,
    Page,
    PlanProjection,
    ReadinessProjection,
    RetentionPolicyProjection,
    RetentionPreviewProjection,
    SubmitTurnResult,
    SyncProjection,
    TokenProjection,
    ToolProjection,
    TurnProjection,
)
from talktoharnesses.domain.transcripts import TranscriptDocument
from talktoharnesses.domain.turn_summaries import ConversationUsage, TurnSummaries

try:
    import httpx
except ModuleNotFoundError as exc:  # pragma: no cover - exercised in packaging isolation tests
    if exc.name == "httpx":
        raise ModuleNotFoundError(
            "httpx is required for talktoharnesses.client; "
            'install with: pip install "talktoharnesses[client]"'
        ) from exc
    raise

from talktoharnesses._client_auth import StaticBearerAuth, TokenProviderAuth

__all__ = [
    "APIError",
    "AsyncTalkToHarnessesClient",
    "ConversationStreamItem",
]

ConversationStreamItem: TypeAlias = ConversationEvent | ConversationSnapshot | SyncProjection

_TModel = TypeVar("_TModel", bound=BaseModel)

_PAGE_HARNESS = TypeAdapter(Page[HarnessProjection])
_PAGE_CONVERSATION = TypeAdapter(Page[ConversationShell])
_PAGE_SEARCH = TypeAdapter(Page[ConversationSearchHit])
_PAGE_TURN = TypeAdapter(Page[TurnProjection])
_CONVERSATION_USAGE = TypeAdapter(tuple[ConversationUsage, ...])
_PAGE_MESSAGE = TypeAdapter(Page[MessageProjection])
_PAGE_TOOL = TypeAdapter(Page[ToolProjection])
_PAGE_PLAN = TypeAdapter(Page[PlanProjection])
_PAGE_ACTIVITY = TypeAdapter(Page[ActivityProjection])
_PAGE_INTERACTION = TypeAdapter(Page[InteractionProjection])
_PAGE_APPROVAL_RULE = TypeAdapter(Page[ApprovalRuleProjection])
_PAGE_INTERACTION_AUDIT = TypeAdapter(Page[InteractionAuditProjection])
_HARNESS_MODELS = TypeAdapter(tuple[HarnessModelInfo, ...])
_HARNESS_MODES = TypeAdapter(tuple[HarnessModeInfo, ...])
_CREDENTIALS = TypeAdapter(tuple[CredentialStatus, ...])
_HARNESS_PROVIDERS = TypeAdapter(tuple[HarnessProviderStatus, ...])
_LOGINS = TypeAdapter(tuple[LoginFlow, ...])
_HEALTH = TypeAdapter(dict[str, str])

_BACKOFF_CAP_S = 30.0
_BACKOFF_INITIAL_S = 1.0
# Wait between commands the worker refused without a ``Retry-After``; the
# floor keeps a ``0`` hint from turning the wait into a busy loop.
_COMMAND_RETRY_DEFAULT_S = 1.0
_COMMAND_RETRY_MIN_S = 0.1
# A transcript import answers only after the server started a session and
# seeded the transcript as a full model turn. This covers the server's
# default ``RuntimePolicy`` start and seed limits (370s) with room for the
# sandbox to prepare; the client cannot import that policy without the runtime.
IMPORT_TIMEOUT_SECONDS = 600.0
# A probe answers only after the harness was launched and asked for its models.
# The server names what went wrong when that takes too long, so the client has to
# outlast it: the wait for the sandbox (60s) and the request to the split (90s).
PROBE_TIMEOUT_SECONDS = 180.0

logger = logging.getLogger(__name__)


class _UnsetType:
    __slots__ = ()


_UNSET = _UnsetType()
_Timeout: TypeAlias = float | None | _UnsetType


class APIError(Exception):
    """Typed failure for non-success HTTP responses from the API.

    ``retry_after`` is the response's ``Retry-After`` in seconds, when present.
    """

    status_code: int
    code: str | None
    message: str
    retry_after: float | None

    def __init__(
        self,
        status_code: int,
        code: str | None,
        message: str,
        *,
        retry_after: float | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retry_after = retry_after
        super().__init__(self._format())

    def _format(self) -> str:
        if self.code is not None:
            return f"HTTP {self.status_code} [{self.code}]: {self.message}"
        return f"HTTP {self.status_code}: {self.message}"

    @classmethod
    def from_response(cls, response: httpx.Response) -> APIError:
        retry_after = _retry_after_seconds(response)
        try:
            projection = ErrorProjection.model_validate_json(response.content)
        except Exception:  # noqa: BLE001 — fall back to generic safe message
            return cls(response.status_code, None, "HTTP request failed", retry_after=retry_after)
        return cls(
            response.status_code,
            projection.code,
            projection.message,
            retry_after=retry_after,
        )


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Parse ``Retry-After`` as delta-seconds or an HTTP-date; ``None`` if absent or invalid."""
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            return None
        return max(0.0, (when - datetime.now(UTC)).total_seconds())
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _normalize_base_url(base_url: str) -> str:
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("base_url must be an absolute http or https URL")
    return base_url.rstrip("/") + "/"


def _provider_segment(provider: str) -> str:
    """Validate and percent-encode a single ``tth-harness`` provider path segment."""
    if (
        not provider
        or provider in {".", ".."}
        or "/" in provider
        or "\\" in provider
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in provider)
    ):
        raise ValueError(f"Invalid tth-harness provider identifier {provider!r}.")
    return quote(provider, safe="")


class AsyncTalkToHarnessesClient:
    """Async client for the versioned talktoharnesses HTTP/SSE API."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        token_provider: Callable[[], Awaitable[str]] | None = None,
        on_token_rejected: Callable[[str], Awaitable[None]] | None = None,
        timeout: float | None = 30.0,
        command_retry_seconds: float = 0.0,
        verify: ssl.SSLContext | bool = True,
    ) -> None:
        # ``verify``: a caller that builds many clients passes one TLS context
        # for all of them. Left at True, every client builds its own, which
        # loads the CA bundle each time (a few milliseconds), also for an
        # ``http://`` address.
        if token is not None and token_provider is not None:
            raise ValueError("token and token_provider are mutually exclusive")
        if on_token_rejected is not None and token_provider is None:
            raise ValueError("on_token_rejected requires token_provider")
        self._base_url = _normalize_base_url(base_url)
        self._auth: StaticBearerAuth | TokenProviderAuth = (
            TokenProviderAuth(token_provider, on_token_rejected)
            if token_provider is not None
            else StaticBearerAuth(token)
        )
        self._timeout = timeout
        self._command_retry_seconds = command_retry_seconds
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout,
            auth=self._auth,
            headers={"User-Agent": f"talktoharnesses/{__version__}"},
            verify=verify,
        )

    @property
    def token(self) -> str | None:
        return self._auth.token if isinstance(self._auth, StaticBearerAuth) else None

    async def __aenter__(self) -> AsyncTalkToHarnessesClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _resolved_timeout(self, timeout: _Timeout) -> float | None:
        if isinstance(timeout, _UnsetType):
            return self._timeout
        return timeout

    def _timeout_of_at_least(self, seconds: float, timeout: _Timeout) -> float | None:
        """``timeout``, or for an unset one the client's own raised to ``seconds``."""
        if isinstance(timeout, _UnsetType):
            return None if self._timeout is None else max(self._timeout, seconds)
        return timeout

    async def _command(
        self,
        path: str,
        *,
        body: dict[str, Any] | None,
        idempotency_key: str,
        timeout: _Timeout,
        accepted: int | Sequence[int] = 202,
    ) -> httpx.Response:
        """POST an idempotent command, waiting out a worker that cannot take it yet.

        The API refuses turns, steers, and harness switches with 503
        ``worker_unavailable`` while its command worker is not ready. Such a
        refusal is retried with the same idempotency key after its
        ``Retry-After`` for up to the client's ``command_retry_seconds`` (off by
        default); every other error, and the last refusal once that budget is
        spent, is raised.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._command_retry_seconds
        while True:
            try:
                return await self._request(
                    "POST",
                    path,
                    accepted=accepted,
                    json=body,
                    headers={"Idempotency-Key": idempotency_key},
                    timeout=timeout,
                )
            except APIError as exc:
                remaining = deadline - loop.time()
                if exc.code != ErrorCode.WORKER_UNAVAILABLE.value or remaining <= 0:
                    raise
                hint = _COMMAND_RETRY_DEFAULT_S if exc.retry_after is None else exc.retry_after
                delay = min(max(hint, _COMMAND_RETRY_MIN_S), remaining)
                logger.warning("Command worker unavailable; retrying %s in %.1fs", path, delay)
                await asyncio.sleep(delay)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        accepted: int | Sequence[int],
        params: Mapping[str, str | int | bool | Sequence[str] | None] | None = None,
        json: Any | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: _Timeout = _UNSET,
    ) -> httpx.Response:
        accepted_set = {accepted} if isinstance(accepted, int) else set(accepted)
        query: dict[str, str | int | bool | Sequence[str]] | None = None
        if params is not None:
            filtered = {key: value for key, value in params.items() if value is not None}
            query = filtered or None
        response = await self._client.request(
            method,
            path,
            params=query,
            json=json,
            headers=headers,
            timeout=self._resolved_timeout(timeout),
        )
        if response.status_code not in accepted_set:
            raise APIError.from_response(response)
        return response

    @staticmethod
    def _parse_model(model: type[_TModel], response: httpx.Response) -> _TModel:
        return model.model_validate_json(response.content)

    # ------------------------------------------------------------------
    # System and authentication
    # ------------------------------------------------------------------

    async def get_sandbox_policy(
        self, policy_id: UUID, *, revision: int | None = None
    ) -> SandboxPolicyRevision:
        response = await self._request(
            "GET", f"sandbox-policies/{policy_id}", accepted=200, params={"revision": revision}
        )
        return self._parse_model(SandboxPolicyRevision, response)

    async def save_sandbox_policy(
        self, policy_id: UUID, request: SaveSandboxPolicy
    ) -> SandboxPolicyRevision:
        response = await self._request(
            "PUT",
            f"sandbox-policies/{policy_id}",
            accepted=200,
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(SandboxPolicyRevision, response)

    async def health(self, *, timeout: _Timeout = _UNSET) -> dict[str, str]:
        response = await self._request("GET", "health", accepted=200, timeout=timeout)
        return _HEALTH.validate_json(response.content)

    async def ready(self, *, timeout: _Timeout = _UNSET) -> ReadinessProjection:
        response = await self._request("GET", "ready", accepted=(200, 503), timeout=timeout)
        return self._parse_model(ReadinessProjection, response)

    async def rotate_token(self, *, timeout: _Timeout = _UNSET) -> TokenProjection:
        if not isinstance(self._auth, StaticBearerAuth):
            raise ValueError("Rotate tokens through the token_provider's credential store")
        response = await self._request("POST", "auth/token/rotate", accepted=200, timeout=timeout)
        projection = self._parse_model(TokenProjection, response)
        self._auth.token = projection.token
        return projection

    async def revoke_token(self, *, timeout: _Timeout = _UNSET) -> None:
        if not isinstance(self._auth, StaticBearerAuth):
            raise ValueError("Revoke tokens through the token_provider's credential store")
        await self._request("POST", "auth/token/revoke", accepted=204, timeout=timeout)
        self._auth.token = None

    # ------------------------------------------------------------------
    # Harnesses
    # ------------------------------------------------------------------

    async def list_harnesses(
        self,
        *,
        cursor: str | None = None,
        limit: int = 50,
        timeout: _Timeout = _UNSET,
    ) -> Page[HarnessProjection]:
        response = await self._request(
            "GET",
            "harnesses",
            accepted=200,
            params={"cursor": cursor, "limit": limit},
            timeout=timeout,
        )
        return _PAGE_HARNESS.validate_json(response.content)

    async def create_harness(
        self,
        *,
        name: str,
        configuration: HarnessConfiguration,
        timeout: _Timeout = _UNSET,
    ) -> HarnessProjection:
        response = await self._request(
            "POST",
            "harnesses",
            accepted=201,
            json={
                "name": name,
                "configuration": configuration.model_dump(mode="json", exclude_none=True),
            },
            timeout=timeout,
        )
        return self._parse_model(HarnessProjection, response)

    async def get_harness(
        self,
        harness_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> HarnessProjection:
        response = await self._request(
            "GET",
            f"harnesses/{harness_id}",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(HarnessProjection, response)

    async def delete_harness(self, harness_id: UUID, *, timeout: _Timeout = _UNSET) -> None:
        await self._request(
            "DELETE",
            f"harnesses/{harness_id}",
            accepted=204,
            timeout=timeout,
        )

    async def probe_harness(
        self,
        harness_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> HarnessProbeProjection:
        """Launch the harness and store what it can do.

        An unset ``timeout`` waits at least ``PROBE_TIMEOUT_SECONDS``, so that a
        harness that hangs is reported by the server, which names it.
        """
        response = await self._request(
            "POST",
            f"harnesses/{harness_id}/probe",
            accepted=200,
            timeout=self._timeout_of_at_least(PROBE_TIMEOUT_SECONDS, timeout),
        )
        return self._parse_model(HarnessProbeProjection, response)

    async def list_credentials(
        self,
        *,
        timeout: _Timeout = _UNSET,
    ) -> tuple[CredentialStatus, ...]:
        """Every harness kind's provider credential on the host, the same for
        every user."""
        response = await self._request(
            "GET",
            "credentials",
            accepted=200,
            timeout=timeout,
        )
        return _CREDENTIALS.validate_json(response.content)

    async def list_harness_providers(
        self,
        *,
        timeout: _Timeout = _UNSET,
    ) -> tuple[HarnessProviderStatus, ...]:
        """Configuration status of every ``tth-harness`` provider on the host."""
        response = await self._request(
            "GET",
            "credentials/harness/providers",
            accepted=200,
            timeout=timeout,
        )
        return _HARNESS_PROVIDERS.validate_json(response.content)

    async def save_harness_provider(
        self,
        provider: str,
        update: HarnessProviderConfigUpdate,
        *,
        timeout: _Timeout = _UNSET,
    ) -> HarnessProviderStatus:
        """Save a managed ``tth-harness`` provider configuration on the host."""
        response = await self._request(
            "PUT",
            f"credentials/harness/providers/{_provider_segment(provider)}",
            accepted=200,
            json=update.model_dump(mode="json", exclude_unset=True),
            timeout=timeout,
        )
        return self._parse_model(HarnessProviderStatus, response)

    async def delete_harness_provider(
        self,
        provider: str,
        *,
        timeout: _Timeout = _UNSET,
    ) -> HarnessProviderStatus:
        """Remove a managed ``tth-harness`` provider configuration on the host."""
        response = await self._request(
            "DELETE",
            f"credentials/harness/providers/{_provider_segment(provider)}",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(HarnessProviderStatus, response)

    # Provider sign-ins need the ``manage_provider_logins`` permission.

    async def start_login(
        self,
        kind: HarnessKind,
        *,
        terminal: bool = False,
        columns: int | None = None,
        rows: int | None = None,
        timeout: _Timeout = _UNSET,
    ) -> LoginFlow:
        """Start a sign-in of ``kind`` on the host; ``terminal`` asks for its
        CLI's own terminal. Raises ``login_in_progress`` while one runs."""
        request = StartLogin(terminal=terminal, columns=columns, rows=rows)
        response = await self._request(
            "POST",
            f"credentials/{kind.value}/logins",
            accepted=201,
            json=request.model_dump(mode="json"),
            timeout=timeout,
        )
        return self._parse_model(LoginFlow, response)

    async def list_logins(
        self, kind: HarnessKind, *, timeout: _Timeout = _UNSET
    ) -> tuple[LoginFlow, ...]:
        """The kind's sign-ins the host still knows, newest first."""
        response = await self._request(
            "GET", f"credentials/{kind.value}/logins", accepted=200, timeout=timeout
        )
        return _LOGINS.validate_json(response.content)

    async def get_login(
        self, kind: HarnessKind, login_id: UUID, *, timeout: _Timeout = _UNSET
    ) -> LoginFlow:
        response = await self._request(
            "GET", f"credentials/{kind.value}/logins/{login_id}", accepted=200, timeout=timeout
        )
        return self._parse_model(LoginFlow, response)

    async def answer_login(
        self,
        kind: HarnessKind,
        login_id: UUID,
        answer: LoginAnswer,
        *,
        timeout: _Timeout = _UNSET,
    ) -> LoginFlow:
        """Answer the interaction a waiting sign-in carries."""
        response = await self._request(
            "POST",
            f"credentials/{kind.value}/logins/{login_id}/respond",
            accepted=200,
            json=answer.model_dump(mode="json"),
            timeout=timeout,
        )
        return self._parse_model(LoginFlow, response)

    async def cancel_login(
        self, kind: HarnessKind, login_id: UUID, *, timeout: _Timeout = _UNSET
    ) -> LoginFlow:
        response = await self._request(
            "POST",
            f"credentials/{kind.value}/logins/{login_id}/cancel",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(LoginFlow, response)

    async def get_login_output(
        self,
        kind: HarnessKind,
        login_id: UUID,
        *,
        after: int = 0,
        timeout: _Timeout = _UNSET,
    ) -> LoginOutput:
        """What the sign-in's CLI wrote to its terminal after byte ``after``."""
        response = await self._request(
            "GET",
            f"credentials/{kind.value}/logins/{login_id}/output",
            accepted=200,
            params={"after": after},
            timeout=timeout,
        )
        return self._parse_model(LoginOutput, response)

    async def stream_login(
        self, kind: HarnessKind, login_id: UUID, *, after: int = 0
    ) -> AsyncIterator[LoginFlow | LoginOutput]:
        """The sign-in now, then each change of it and each piece of terminal
        output after byte ``after``, until it has finished. A dropped stream
        ends the iteration; read the flow again and resume from its output."""
        async with self._client.stream(
            "GET",
            f"credentials/{kind.value}/logins/{login_id}/events",
            params={"after": after},
            headers={"Accept": "text/event-stream"},
            timeout=None,
        ) as response:
            if response.status_code != 200:
                await response.aread()
                raise APIError.from_response(response)
            decoder = SseDecoder(max_partial_bytes=None)
            async for chunk in response.aiter_bytes():
                for frame in decoder.feed(chunk):
                    if frame.event == "state":
                        yield LoginFlow.model_validate_json(frame.data)
                    elif frame.event == "output":
                        yield LoginOutput.model_validate_json(frame.data)

    async def sign_out(self, kind: HarnessKind, *, timeout: _Timeout = _UNSET) -> None:
        """Remove the login the host made for ``kind`` through a sign-in. A
        login made on the host itself, or a configured file, stays."""
        await self._request("DELETE", f"credentials/{kind.value}", accepted=204, timeout=timeout)

    async def get_harness_sandbox(
        self,
        harness_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> SandboxStatus:
        response = await self._request(
            "GET",
            f"harnesses/{harness_id}/sandbox",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(SandboxStatus, response)

    async def prepare_harness_sandbox(
        self,
        harness_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> SandboxStatus:
        """Begin preparing the harness's sandbox; answers without waiting for it."""
        response = await self._request(
            "POST",
            f"harnesses/{harness_id}/sandbox/prepare",
            accepted=202,
            timeout=timeout,
        )
        return self._parse_model(SandboxStatus, response)

    async def get_harness_capabilities(
        self,
        harness_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> HarnessProbeProjection:
        response = await self._request(
            "GET",
            f"harnesses/{harness_id}/capabilities",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(HarnessProbeProjection, response)

    async def get_harness_models(
        self,
        harness_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> tuple[HarnessModelInfo, ...]:
        response = await self._request(
            "GET",
            f"harnesses/{harness_id}/models",
            accepted=200,
            timeout=timeout,
        )
        return _HARNESS_MODELS.validate_json(response.content)

    async def get_harness_modes(
        self,
        harness_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> tuple[HarnessModeInfo, ...]:
        response = await self._request(
            "GET",
            f"harnesses/{harness_id}/modes",
            accepted=200,
            timeout=timeout,
        )
        return _HARNESS_MODES.validate_json(response.content)

    # ------------------------------------------------------------------
    # Conversations and transcripts
    # ------------------------------------------------------------------

    async def list_conversations(
        self,
        *,
        cursor: str | None = None,
        limit: int = 50,
        include_archived: bool = True,
        ids: Collection[UUID] | None = None,
        timeout: _Timeout = _UNSET,
    ) -> Page[ConversationShell]:
        """Page the owner's conversation shells, newest update first.

        ``ids`` limits the page to those conversations (at most 200 per
        request); ids that are not the owner's, deleted, or archived while
        ``include_archived`` is false are left out. An empty ``ids`` asks for
        no conversation and returns an empty page without a request.
        """
        if ids is not None and not ids:
            return Page[ConversationShell](items=(), next_cursor=None)
        response = await self._request(
            "GET",
            "conversations",
            accepted=200,
            params={
                "cursor": cursor,
                "limit": limit,
                "include_archived": include_archived,
                "ids": None if ids is None else [str(cid) for cid in ids],
            },
            timeout=timeout,
        )
        return _PAGE_CONVERSATION.validate_json(response.content)

    async def create_conversation(
        self,
        harness_id: UUID,
        *,
        title: str | None = None,
        approval_subject: str | None = None,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        body: dict[str, Any] = {"harness_id": str(harness_id)}
        if title is not None:
            body["title"] = title
        if approval_subject is not None:
            body["approval_subject"] = approval_subject
        response = await self._request(
            "POST",
            "conversations",
            accepted=201,
            json=body,
            timeout=timeout,
        )
        return self._parse_model(ConversationSnapshot, response)

    async def import_transcript(
        self,
        harness_id: UUID,
        document: TranscriptDocument,
        *,
        idempotency_key: str | None = None,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        """Import a transcript as a new conversation seeded into a fresh session.

        The server seeds the transcript as a full model turn before it answers,
        so an unset ``timeout`` waits at least ``IMPORT_TIMEOUT_SECONDS``.
        Retrying with the same ``idempotency_key`` (one is generated when none
        is given) returns the conversation the first attempt created instead
        of importing it twice; pass a stable key to make re-submissions safe.
        """
        response = await self._request(
            "POST",
            "conversations/import",
            accepted=201,
            json={
                "harness_id": str(harness_id),
                "document": document.model_dump(mode="json"),
            },
            headers={"Idempotency-Key": idempotency_key or str(uuid4())},
            timeout=self._timeout_of_at_least(IMPORT_TIMEOUT_SECONDS, timeout),
        )
        return self._parse_model(ConversationSnapshot, response)

    async def fork_conversation(
        self,
        conversation_id: UUID,
        harness_id: UUID,
        *,
        through_turn_id: UUID | None = None,
        approval_subject: str | None = None,
        idempotency_key: str | None = None,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        """Fork a conversation: a new one on ``harness_id`` that begins with a
        copy of its turns that have ended, or of those up to
        ``through_turn_id``, and a fresh session told them.

        Neither conversation changes the other afterwards. The server tells
        the new session the history as a full model turn before it answers,
        so an unset ``timeout`` waits at least ``IMPORT_TIMEOUT_SECONDS``.
        Retrying with the same ``idempotency_key`` (one is generated when none
        is given) returns the fork the first attempt made instead of forking
        twice; pass a stable key to make re-submissions safe.
        """
        body: dict[str, Any] = {"harness_id": str(harness_id)}
        if through_turn_id is not None:
            body["through_turn_id"] = str(through_turn_id)
        if approval_subject is not None:
            body["approval_subject"] = approval_subject
        response = await self._request(
            "POST",
            f"conversations/{conversation_id}/fork",
            accepted=201,
            json=body,
            headers={"Idempotency-Key": idempotency_key or str(uuid4())},
            timeout=self._timeout_of_at_least(IMPORT_TIMEOUT_SECONDS, timeout),
        )
        return self._parse_model(ConversationSnapshot, response)

    async def search_conversations(
        self,
        query: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
        timeout: _Timeout = _UNSET,
    ) -> Page[ConversationSearchHit]:
        response = await self._request(
            "GET",
            "conversations/search",
            accepted=200,
            params={"q": query, "cursor": cursor, "limit": limit},
            timeout=timeout,
        )
        return _PAGE_SEARCH.validate_json(response.content)

    async def get_conversation(
        self,
        conversation_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        response = await self._request(
            "GET",
            f"conversations/{conversation_id}",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(ConversationSnapshot, response)

    async def archive_conversation(
        self,
        conversation_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        response = await self._request(
            "POST",
            f"conversations/{conversation_id}/archive",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(ConversationSnapshot, response)

    async def unarchive_conversation(
        self,
        conversation_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        response = await self._request(
            "POST",
            f"conversations/{conversation_id}/unarchive",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(ConversationSnapshot, response)

    async def rename_conversation(
        self,
        conversation_id: UUID,
        *,
        title: str | None,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        """Give the conversation a title, or with None take it away again."""
        response = await self._request(
            "PUT",
            f"conversations/{conversation_id}/title",
            accepted=200,
            json={"title": title},
            timeout=timeout,
        )
        return self._parse_model(ConversationSnapshot, response)

    async def pin_conversation(
        self,
        conversation_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        response = await self._request(
            "POST",
            f"conversations/{conversation_id}/pin",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(ConversationSnapshot, response)

    async def unpin_conversation(
        self,
        conversation_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        response = await self._request(
            "POST",
            f"conversations/{conversation_id}/unpin",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(ConversationSnapshot, response)

    async def snooze_conversation(
        self,
        conversation_id: UUID,
        *,
        until: datetime,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        response = await self._request(
            "POST",
            f"conversations/{conversation_id}/snooze",
            accepted=200,
            json={"until": until.isoformat()},
            timeout=timeout,
        )
        return self._parse_model(ConversationSnapshot, response)

    async def unsnooze_conversation(
        self,
        conversation_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        response = await self._request(
            "POST",
            f"conversations/{conversation_id}/unsnooze",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(ConversationSnapshot, response)

    async def delete_conversation(
        self,
        conversation_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> None:
        await self._request(
            "DELETE",
            f"conversations/{conversation_id}",
            accepted=204,
            timeout=timeout,
        )

    async def set_retention_exemption(
        self,
        conversation_id: UUID,
        *,
        exempt: bool,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        response = await self._request(
            "PUT",
            f"conversations/{conversation_id}/retention-exemption",
            accepted=200,
            json={"exempt": exempt},
            timeout=timeout,
        )
        return self._parse_model(ConversationSnapshot, response)

    async def export_transcript(
        self,
        conversation_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> TranscriptDocument:
        response = await self._request(
            "GET",
            f"conversations/{conversation_id}/transcript",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(TranscriptDocument, response)

    # ------------------------------------------------------------------
    # Retention
    # ------------------------------------------------------------------

    async def get_retention_policy(
        self,
        *,
        timeout: _Timeout = _UNSET,
    ) -> RetentionPolicyProjection:
        response = await self._request("GET", "retention", accepted=200, timeout=timeout)
        return self._parse_model(RetentionPolicyProjection, response)

    async def replace_retention_policy(
        self,
        months: int,
        *,
        timeout: _Timeout = _UNSET,
    ) -> RetentionPolicyProjection:
        response = await self._request(
            "PUT",
            "retention",
            accepted=200,
            json={"months": months},
            timeout=timeout,
        )
        return self._parse_model(RetentionPolicyProjection, response)

    async def preview_retention(
        self,
        *,
        timeout: _Timeout = _UNSET,
    ) -> RetentionPreviewProjection:
        response = await self._request("GET", "retention/preview", accepted=200, timeout=timeout)
        return self._parse_model(RetentionPreviewProjection, response)

    # ------------------------------------------------------------------
    # History pages
    # ------------------------------------------------------------------

    async def page_turns(
        self,
        conversation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
        timeout: _Timeout = _UNSET,
    ) -> Page[TurnProjection]:
        response = await self._request(
            "GET",
            f"conversations/{conversation_id}/turns",
            accepted=200,
            params={"cursor": cursor, "limit": limit},
            timeout=timeout,
        )
        return _PAGE_TURN.validate_json(response.content)

    async def get_turn_model_calls(
        self,
        conversation_id: UUID,
        turn_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> TurnModelCalls:
        """What the turn's harness sent its model on each model call, read from
        the harness's own records once the turn ended.

        ``status`` says whether they were recorded; when they were,
        ``capture.sections`` holds every section the calls sent once, with its
        length and the call of the conversation that sent it first, but not
        its text (``get_model_call_sections``). Raises APIError ``not_found``
        for an unknown conversation or a turn not in it.
        """
        response = await self._request(
            "GET",
            f"conversations/{conversation_id}/turns/{turn_id}/model-calls",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(TurnModelCalls, response)

    async def get_model_call_sections(
        self,
        conversation_id: UUID,
        turn_id: UUID,
        index: int,
        *,
        timeout: _Timeout = _UNSET,
    ) -> ModelCallSections:
        """The full text of every section model call ``index`` of the turn
        sent, once each, in the order first sent. Raises APIError
        ``not_found`` for an unknown conversation, a turn not in it, or a call
        not recorded.
        """
        response = await self._request(
            "GET",
            f"conversations/{conversation_id}/turns/{turn_id}/model-calls/{index}/sections",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(ModelCallSections, response)

    async def query_turns(
        self,
        *,
        conversation_ids: Collection[UUID],
        before: datetime | None = None,
        before_id: UUID | None = None,
        since: datetime | None = None,
        statuses: Collection[TurnStatus | str] | None = None,
        harness_kinds: Collection[HarnessKind | str] | None = None,
        text: str | None = None,
        text_before: str | None = None,
        limit: int = 50,
        timeout: _Timeout = _UNSET,
    ) -> TurnSummaries:
        """Read turns across conversations, newest first (``created_at``, then id).

        Ids that are not the owner's or are deleted are ignored (at most 1000).
        Continue a page with ``before``/``before_id`` set to its last item's
        ``created_at``/``id``. ``text`` matches the message; with
        ``text_before`` only its part before that marker. An empty
        ``conversation_ids`` returns no turns without a request.
        """
        if not conversation_ids:
            return TurnSummaries()
        body: dict[str, Any] = {
            "conversation_ids": [str(cid) for cid in conversation_ids],
            "limit": limit,
        }
        if before is not None:
            body["before"] = before.isoformat()
        if before_id is not None:
            body["before_id"] = str(before_id)
        if since is not None:
            body["since"] = since.isoformat()
        if statuses is not None:
            body["statuses"] = [TurnStatus(status).value for status in statuses]
        if harness_kinds is not None:
            body["harness_kinds"] = [HarnessKind(kind).value for kind in harness_kinds]
        if text is not None:
            body["text"] = text
        if text_before is not None:
            body["text_before"] = text_before
        response = await self._request(
            "POST", "turns/query", accepted=200, json=body, timeout=timeout
        )
        return self._parse_model(TurnSummaries, response)

    async def conversation_usage(
        self,
        ids: Collection[UUID],
        *,
        timeout: _Timeout = _UNSET,
    ) -> tuple[ConversationUsage, ...]:
        """Turn counts and summed usage of the owner's conversations among ``ids``
        (at most 200); others are left out. An empty ``ids`` returns ``()``
        without a request."""
        if not ids:
            return ()
        response = await self._request(
            "GET",
            "conversations/usage",
            accepted=200,
            params={"ids": [str(cid) for cid in ids]},
            timeout=timeout,
        )
        return _CONVERSATION_USAGE.validate_json(response.content)

    async def page_messages(
        self,
        conversation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
        timeout: _Timeout = _UNSET,
    ) -> Page[MessageProjection]:
        response = await self._request(
            "GET",
            f"conversations/{conversation_id}/messages",
            accepted=200,
            params={"cursor": cursor, "limit": limit},
            timeout=timeout,
        )
        return _PAGE_MESSAGE.validate_json(response.content)

    async def page_tools(
        self,
        conversation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
        timeout: _Timeout = _UNSET,
    ) -> Page[ToolProjection]:
        response = await self._request(
            "GET",
            f"conversations/{conversation_id}/tools",
            accepted=200,
            params={"cursor": cursor, "limit": limit},
            timeout=timeout,
        )
        return _PAGE_TOOL.validate_json(response.content)

    async def page_plans(
        self,
        conversation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
        timeout: _Timeout = _UNSET,
    ) -> Page[PlanProjection]:
        response = await self._request(
            "GET",
            f"conversations/{conversation_id}/plans",
            accepted=200,
            params={"cursor": cursor, "limit": limit},
            timeout=timeout,
        )
        return _PAGE_PLAN.validate_json(response.content)

    async def page_activity(
        self,
        conversation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
        timeout: _Timeout = _UNSET,
    ) -> Page[ActivityProjection]:
        response = await self._request(
            "GET",
            f"conversations/{conversation_id}/activity",
            accepted=200,
            params={"cursor": cursor, "limit": limit},
            timeout=timeout,
        )
        return _PAGE_ACTIVITY.validate_json(response.content)

    # ------------------------------------------------------------------
    # Turn and conversation control
    # ------------------------------------------------------------------

    async def submit_turn(
        self,
        conversation_id: UUID,
        *,
        prompt: str,
        idempotency_key: str,
        model: str | None = None,
        timeout: _Timeout = _UNSET,
    ) -> SubmitTurnResult:
        body: dict[str, Any] = {"prompt": prompt}
        if model is not None:
            body["model"] = model
        response = await self._command(
            f"conversations/{conversation_id}/turns",
            body=body,
            idempotency_key=idempotency_key,
            timeout=timeout,
        )
        return self._parse_model(SubmitTurnResult, response)

    async def edit_queued_prompt(
        self,
        conversation_id: UUID,
        *,
        prompt: str,
        timeout: _Timeout = _UNSET,
    ) -> ConversationSnapshot:
        response = await self._request(
            "PATCH",
            f"conversations/{conversation_id}/queued-prompt",
            accepted=200,
            json={"prompt": prompt},
            timeout=timeout,
        )
        return self._parse_model(ConversationSnapshot, response)

    async def cancel_queued_prompt(
        self,
        conversation_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> CommandProjection | None:
        response = await self._request(
            "DELETE",
            f"conversations/{conversation_id}/queued-prompt",
            accepted=(200, 204),
            timeout=timeout,
        )
        if response.status_code == 204:
            return None
        return self._parse_model(CommandProjection, response)

    async def steer(
        self,
        conversation_id: UUID,
        *,
        prompt: str,
        idempotency_key: str,
        timeout: _Timeout = _UNSET,
    ) -> CommandProjection:
        response = await self._command(
            f"conversations/{conversation_id}/steer",
            body={"prompt": prompt},
            idempotency_key=idempotency_key,
            timeout=timeout,
        )
        return self._parse_model(CommandProjection, response)

    async def switch_harness(
        self,
        conversation_id: UUID,
        *,
        harness_id: UUID,
        idempotency_key: str,
        timeout: _Timeout = _UNSET,
    ) -> CommandProjection:
        response = await self._command(
            f"conversations/{conversation_id}/switch",
            body={"harness_id": str(harness_id)},
            idempotency_key=idempotency_key,
            timeout=timeout,
        )
        return self._parse_model(CommandProjection, response)

    async def refresh_sandbox_policy(
        self,
        conversation_id: UUID,
        *,
        idempotency_key: str,
        timeout: _Timeout = _UNSET,
    ) -> CommandProjection | None:
        """Switch an idle conversation onto its sandbox policy's latest revision.

        Returns the accepted switch command, which reports its outcome as a
        ``harness_switched`` or ``harness_switch_failed`` event, or ``None``
        when the conversation already runs the latest revision.
        """
        response = await self._command(
            f"conversations/{conversation_id}/sandbox-policy/refresh",
            body=None,
            idempotency_key=idempotency_key,
            timeout=timeout,
            accepted=(202, 204),
        )
        if response.status_code == 204:
            return None
        return self._parse_model(CommandProjection, response)

    async def interrupt(
        self,
        conversation_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> CommandProjection:
        response = await self._request(
            "POST",
            f"conversations/{conversation_id}/interrupt",
            accepted=202,
            timeout=timeout,
        )
        return self._parse_model(CommandProjection, response)

    async def close_runtime(
        self,
        conversation_id: UUID,
        *,
        release_sandbox: bool = False,
        timeout: _Timeout = _UNSET,
    ) -> None:
        """Release the conversation's idle harness process; the next turn resumes it.

        ``release_sandbox`` also stops the conversation's sandbox once no other
        runtime uses it; its volumes stay, so the conversation still resumes.
        """
        await self._request(
            "POST",
            f"conversations/{conversation_id}/runtime/close",
            accepted=204,
            params={"release_sandbox": release_sandbox},
            timeout=timeout,
        )

    # ------------------------------------------------------------------
    # Interactions
    # ------------------------------------------------------------------

    async def list_interactions(
        self,
        conversation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
        timeout: _Timeout = _UNSET,
    ) -> Page[InteractionProjection]:
        response = await self._request(
            "GET",
            f"conversations/{conversation_id}/interactions",
            accepted=200,
            params={"cursor": cursor, "limit": limit},
            timeout=timeout,
        )
        return _PAGE_INTERACTION.validate_json(response.content)

    async def update_interaction_draft(
        self,
        conversation_id: UUID,
        interaction_id: UUID,
        *,
        draft: dict[str, Any],
        timeout: _Timeout = _UNSET,
    ) -> InteractionProjection:
        response = await self._request(
            "PATCH",
            f"conversations/{conversation_id}/interactions/{interaction_id}/draft",
            accepted=200,
            json={"draft": draft},
            timeout=timeout,
        )
        return self._parse_model(InteractionProjection, response)

    async def resolve_interaction(
        self,
        conversation_id: UUID,
        interaction_id: UUID,
        *,
        decision: ApprovalDecision | None = None,
        answers: dict[str, Any] | None = None,
        create_rule: ApprovalRuleInput | None = None,
        timeout: _Timeout = _UNSET,
    ) -> CommandProjection:
        payload = InteractionResolutionInput(
            decision=decision,
            answers=answers,
            create_rule=create_rule,
        )
        body = payload.model_dump(mode="json", exclude_none=True)
        response = await self._request(
            "POST",
            f"conversations/{conversation_id}/interactions/{interaction_id}/resolve",
            accepted=202,
            json=body,
            timeout=timeout,
        )
        return self._parse_model(CommandProjection, response)

    # ------------------------------------------------------------------
    # Approval rules and interaction audits
    # ------------------------------------------------------------------

    async def list_approval_rules(
        self,
        *,
        cursor: str | None = None,
        limit: int = 50,
        timeout: _Timeout = _UNSET,
    ) -> Page[ApprovalRuleProjection]:
        response = await self._request(
            "GET",
            "approval-rules",
            accepted=200,
            params={"cursor": cursor, "limit": limit},
            timeout=timeout,
        )
        return _PAGE_APPROVAL_RULE.validate_json(response.content)

    async def create_approval_rule(
        self,
        rule: ApprovalRuleInput,
        *,
        timeout: _Timeout = _UNSET,
    ) -> ApprovalRuleProjection:
        response = await self._request(
            "POST",
            "approval-rules",
            accepted=201,
            json=rule.model_dump(mode="json"),
            timeout=timeout,
        )
        return self._parse_model(ApprovalRuleProjection, response)

    async def get_approval_rule(
        self,
        rule_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> ApprovalRuleProjection:
        response = await self._request(
            "GET",
            f"approval-rules/{rule_id}",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(ApprovalRuleProjection, response)

    async def replace_approval_rule(
        self,
        rule_id: UUID,
        rule: ApprovalRuleInput,
        *,
        timeout: _Timeout = _UNSET,
    ) -> ApprovalRuleProjection:
        response = await self._request(
            "PUT",
            f"approval-rules/{rule_id}",
            accepted=200,
            json=rule.model_dump(mode="json"),
            timeout=timeout,
        )
        return self._parse_model(ApprovalRuleProjection, response)

    async def delete_approval_rule(self, rule_id: UUID, *, timeout: _Timeout = _UNSET) -> None:
        await self._request(
            "DELETE",
            f"approval-rules/{rule_id}",
            accepted=204,
            timeout=timeout,
        )

    async def list_interaction_audits(
        self,
        *,
        cursor: str | None = None,
        limit: int = 50,
        timeout: _Timeout = _UNSET,
    ) -> Page[InteractionAuditProjection]:
        response = await self._request(
            "GET",
            "interaction-audits",
            accepted=200,
            params={"cursor": cursor, "limit": limit},
            timeout=timeout,
        )
        return _PAGE_INTERACTION_AUDIT.validate_json(response.content)

    async def get_interaction_audit(
        self,
        audit_id: UUID,
        *,
        timeout: _Timeout = _UNSET,
    ) -> InteractionAuditProjection:
        response = await self._request(
            "GET",
            f"interaction-audits/{audit_id}",
            accepted=200,
            timeout=timeout,
        )
        return self._parse_model(InteractionAuditProjection, response)

    # ------------------------------------------------------------------
    # SSE event streaming
    # ------------------------------------------------------------------

    def stream_conversation_events(
        self,
        conversation_id: UUID,
        *,
        after_sequence: int = 0,
        timeout: _Timeout = _UNSET,
    ) -> AsyncIterator[ConversationStreamItem]:
        return self._stream_conversation_events(
            conversation_id,
            after_sequence=after_sequence,
            timeout=timeout,
        )

    async def _stream_conversation_events(
        self,
        conversation_id: UUID,
        *,
        after_sequence: int = 0,
        timeout: _Timeout = _UNSET,
    ) -> AsyncGenerator[ConversationStreamItem, None]:
        cursor = after_sequence
        next_delay = _BACKOFF_INITIAL_S
        first_attempt = True
        path = f"conversations/{conversation_id}/events"

        while True:
            if not first_attempt:
                await asyncio.sleep(next_delay)
                next_delay = min(next_delay * 2, _BACKOFF_CAP_S)

            headers: dict[str, str] = {}
            if not first_attempt or cursor != 0:
                headers["Last-Event-ID"] = str(cursor)

            effective = self._resolved_timeout(timeout)
            if effective is None:
                stream_timeout: httpx.Timeout | None = httpx.Timeout(None)
            else:
                stream_timeout = httpx.Timeout(effective, read=None)

            try:
                async with self._client.stream(
                    "GET",
                    path,
                    headers=headers,
                    timeout=stream_timeout,
                ) as response:
                    if response.status_code != 200:
                        await response.aread()
                        raise APIError.from_response(response)

                    content_type = response.headers.get("content-type", "")
                    if not content_type.startswith("text/event-stream"):
                        await response.aread()
                        raise ValueError(
                            f"expected text/event-stream content type, got {content_type!r}"
                        )

                    decoder = SseDecoder(max_partial_bytes=None)
                    try:
                        async for chunk in response.aiter_bytes():
                            for frame in decoder.feed(chunk):
                                item = self._parse_stream_frame(
                                    frame.event,
                                    frame.id,
                                    frame.data,
                                )
                                cursor = item.sequence
                                next_delay = _BACKOFF_INITIAL_S
                                yield item
                                if self._is_terminal_deletion(item):
                                    return
                    except httpx.TransportError:
                        first_attempt = False
                        continue
            except httpx.TransportError:
                first_attempt = False
                continue

            # Clean EOF without a terminal deletion: reconnect.
            first_attempt = False

    @staticmethod
    def _parse_stream_frame(
        event_name: str | None,
        event_id: str | None,
        data: str,
    ) -> ConversationStreamItem:
        if event_name is None or event_id is None or not data:
            raise ValueError("SSE frame missing event, id, or data")
        try:
            sequence = int(event_id)
        except ValueError as exc:
            raise ValueError(f"SSE id is not an integer: {event_id!r}") from exc

        if event_name == "snapshot":
            item: ConversationStreamItem = ConversationSnapshot.model_validate_json(data)
        elif event_name == "sync":
            item = SyncProjection.model_validate_json(data)
        else:
            event = conversation_event_adapter.validate_json(data)
            if event.type != event_name:
                raise ValueError(
                    f"SSE event name {event_name!r} does not match ConversationEvent.type "
                    f"{event.type!r}"
                )
            item = event

        if item.sequence != sequence:
            raise ValueError(f"SSE id {sequence} does not match payload sequence {item.sequence}")
        return item

    @staticmethod
    def _is_terminal_deletion(item: ConversationStreamItem) -> bool:
        if not isinstance(item, ConversationEvent):
            return False
        payload = item.payload
        return (
            isinstance(payload, ConversationMetadataChangedPayload)
            and payload.deleted_at is not None
        )
