"""Thin Ninja route handlers over TalkToHarnessesService."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, cast
from uuid import UUID

from asgiref.sync import sync_to_async
from django.db import connection
from django.http import HttpRequest, StreamingHttpResponse
from ninja import Query, Router
from tth_types.credentials import CredentialStatus
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.logins import LoginAnswer, LoginFlow, LoginOutput, StartLogin
from tth_types.model_calls import ModelCallSections, TurnModelCalls
from tth_types.providers import HarnessProviderConfigUpdate, HarnessProviderStatus
from tth_types.sandbox import SandboxPolicyRevision, SandboxStatus, SaveSandboxPolicy

from talktoharnesses.application.observability import get_observability
from talktoharnesses.application.provider_logins import MANAGE_PROVIDER_LOGINS
from talktoharnesses.django.api.schemas import (
    ApprovalRuleBody,
    CreateConversationBody,
    CreateHarnessBody,
    EditQueuedPromptBody,
    ForkConversationBody,
    ImportTranscriptBody,
    InteractionDraftBody,
    RenameConversationBody,
    ResolveInteractionBody,
    RetentionExemptionBody,
    RetentionPolicyBody,
    SnoozeBody,
    SteerBody,
    SubmitTurnBody,
    SwitchHarnessBody,
    TurnSummaryQueryBody,
)
from talktoharnesses.django.api.sse import open_sse_stream, parse_last_event_id
from talktoharnesses.django.asgi import STARTED_AT, get_service
from talktoharnesses.django.auth import owner_id_for_user, revoke_token, rotate_token
from talktoharnesses.domain.models import (
    ActivityProjection,
    ApprovalRule,
    ApprovalRuleProjection,
    CommandProjection,
    ConversationSearchHit,
    ConversationShell,
    ConversationSnapshot,
    HarnessModeInfo,
    HarnessModelInfo,
    HarnessProbeProjection,
    HarnessProjection,
    HealthProjection,
    InteractionAuditProjection,
    InteractionProjection,
    MessageProjection,
    Page,
    PlanProjection,
    ReadinessProjection,
    RetentionPolicyProjection,
    RetentionPreviewProjection,
    SubmitTurnResult,
    TokenProjection,
    ToolProjection,
    TurnProjection,
)
from talktoharnesses.domain.transcripts import TranscriptDocument
from talktoharnesses.domain.turn_summaries import ConversationUsage, TurnSummaries

router = Router()


@router.get("/sandbox-policies/{policy_id}", response=SandboxPolicyRevision)
async def get_sandbox_policy(
    request: HttpRequest, policy_id: UUID, revision: int | None = None
) -> SandboxPolicyRevision:
    return await get_service().get_sandbox_policy(_owner(request), policy_id, revision)


@router.put("/sandbox-policies/{policy_id}", response=SandboxPolicyRevision)
async def save_sandbox_policy(
    request: HttpRequest, policy_id: UUID, body: SaveSandboxPolicy
) -> SandboxPolicyRevision:
    return await get_service().save_sandbox_policy(_owner(request), policy_id, body)


def _owner(request: HttpRequest) -> str:
    return owner_id_for_user(cast(Any, request).auth)


def _auth_header(request: HttpRequest) -> str | None:
    return request.headers.get("Authorization")


# ---------------------------------------------------------------------------
# Public health / readiness
# ---------------------------------------------------------------------------


@router.get("/health", auth=None, response=HealthProjection)
async def health(request: HttpRequest) -> HealthProjection:
    return HealthProjection(status="ok", started_at=STARTED_AT)


@router.get(
    "/ready",
    auth=None,
    response={200: ReadinessProjection, 503: ReadinessProjection},
)
async def ready(request: HttpRequest) -> tuple[int, ReadinessProjection]:
    from asgiref.sync import sync_to_async

    def _db_ok() -> bool:
        try:
            connection.ensure_connection()
            return bool(connection.is_usable())
        except Exception:
            return False

    not_ready = ReadinessProjection(ready=False, reason="not_ready")
    db_ok = await sync_to_async(_db_ok, thread_sensitive=True)()
    if not db_ok:
        return 503, not_ready
    try:
        service = get_service()
        if await service.is_ready():
            return 200, ReadinessProjection(ready=True, reason="ready")
    except Exception:
        pass
    return 503, not_ready


# ---------------------------------------------------------------------------
# Auth token lifecycle
# ---------------------------------------------------------------------------


@router.post("/auth/token/rotate", response={200: TokenProjection})
async def rotate_auth_token(request: HttpRequest) -> TokenProjection:
    return await rotate_token(_auth_header(request))


@router.post("/auth/token/revoke", response={204: None})
async def revoke_auth_token(request: HttpRequest) -> tuple[int, None]:
    await revoke_token(_auth_header(request))
    return 204, None


# ---------------------------------------------------------------------------
# Provider credentials
# ---------------------------------------------------------------------------


@router.get("/credentials", response=list[CredentialStatus])
async def list_credentials(request: HttpRequest) -> list[CredentialStatus]:
    """Every harness kind's provider credential on this host, the same for
    every user: where it comes from, or how to supply one."""
    return list(await get_service().list_credentials())


async def _require_login_manager(request: HttpRequest) -> None:
    """Sign-ins change a credential every user shares, and show the codes that
    decide whose account it is, so all of it takes a permission of its own."""
    # A user model without Django's permissions grants none.
    has_perm = getattr(cast(Any, request).auth, "has_perm", None)
    if has_perm is None or not await sync_to_async(has_perm)(MANAGE_PROVIDER_LOGINS):
        raise DomainError(
            ErrorCode.PERMISSION_DENIED,
            f"provider sign-ins need the {MANAGE_PROVIDER_LOGINS} permission",
        )


@router.post("/credentials/{kind}/logins", response={201: LoginFlow})
async def start_login(
    request: HttpRequest, kind: HarnessKind, body: StartLogin
) -> tuple[int, LoginFlow]:
    """Start a sign-in of the kind with its own CLI and answer at once with
    the flow; ``GET`` it, or its events, to follow it."""
    await _require_login_manager(request)
    return 201, await get_service().provider_logins.begin(kind, body)


@router.get("/credentials/{kind}/logins", response=list[LoginFlow])
async def list_logins(request: HttpRequest, kind: HarnessKind) -> list[LoginFlow]:
    """The kind's sign-ins this proxy still knows, newest first."""
    await _require_login_manager(request)
    return list(get_service().provider_logins.list(kind))


@router.get("/credentials/{kind}/logins/{login_id}", response=LoginFlow)
async def get_login(request: HttpRequest, kind: HarnessKind, login_id: UUID) -> LoginFlow:
    await _require_login_manager(request)
    return get_service().provider_logins.get(kind, login_id)


@router.post("/credentials/{kind}/logins/{login_id}/respond", response=LoginFlow)
async def answer_login(
    request: HttpRequest, kind: HarnessKind, login_id: UUID, body: LoginAnswer
) -> LoginFlow:
    """Answer the interaction a waiting sign-in carries."""
    await _require_login_manager(request)
    return await get_service().provider_logins.answer(kind, login_id, body)


@router.post("/credentials/{kind}/logins/{login_id}/cancel", response=LoginFlow)
async def cancel_login(request: HttpRequest, kind: HarnessKind, login_id: UUID) -> LoginFlow:
    await _require_login_manager(request)
    return await get_service().provider_logins.cancel(kind, login_id)


@router.get("/credentials/{kind}/logins/{login_id}/output", response=LoginOutput)
async def login_output(
    request: HttpRequest, kind: HarnessKind, login_id: UUID, after: int = 0
) -> LoginOutput:
    """What the sign-in's CLI wrote to its terminal after byte ``after``."""
    await _require_login_manager(request)
    return get_service().provider_logins.output(kind, login_id, after)


@router.get("/credentials/{kind}/logins/{login_id}/events")
async def login_events(
    request: HttpRequest, kind: HarnessKind, login_id: UUID, after: int = 0
) -> StreamingHttpResponse:
    """Server-sent events: the flow as a ``state`` event now and on every
    change, and terminal output after byte ``after`` as ``output`` events,
    until the sign-in has finished."""
    await _require_login_manager(request)
    logins = get_service().provider_logins
    logins.get(kind, login_id)  # a missing flow is a 404, not an empty stream

    async def frames() -> AsyncIterator[str]:
        async for item in logins.events(kind, login_id, after):
            if item is None:
                yield ": keepalive\n\n"
            else:
                event = "state" if isinstance(item, LoginFlow) else "output"
                yield f"event: {event}\ndata: {item.model_dump_json()}\n\n"

    response = StreamingHttpResponse(frames(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


@router.delete("/credentials/{kind}", response={204: None})
async def sign_out(request: HttpRequest, kind: HarnessKind) -> tuple[int, None]:
    """Remove the login this host made for the kind through a sign-in. A login
    made on the host itself, or a configured file, is left alone."""
    await _require_login_manager(request)
    await get_service().provider_logins.sign_out(kind)
    return 204, None


@router.get("/credentials/harness/providers", response=list[HarnessProviderStatus])
async def list_harness_providers(request: HttpRequest) -> list[HarnessProviderStatus]:
    """Configuration status of every ``tth-harness`` provider on this host."""
    return list(await get_service().provider_configs.list())


@router.put("/credentials/harness/providers/{provider}", response=HarnessProviderStatus)
async def save_harness_provider(
    request: HttpRequest, provider: str, body: HarnessProviderConfigUpdate
) -> HarnessProviderStatus:
    """Save a managed ``tth-harness`` provider configuration (base URL and/or API key)."""
    await _require_login_manager(request)
    return await get_service().provider_configs.save(provider, body)


@router.delete("/credentials/harness/providers/{provider}", response=HarnessProviderStatus)
async def delete_harness_provider(request: HttpRequest, provider: str) -> HarnessProviderStatus:
    """Clear the managed ``tth-harness`` provider configuration, reverting to env if set."""
    await _require_login_manager(request)
    return await get_service().provider_configs.delete(provider)


# ---------------------------------------------------------------------------
# Harnesses
# ---------------------------------------------------------------------------


@router.get("/harnesses", response=Page[HarnessProjection])
async def list_harnesses(
    request: HttpRequest,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[HarnessProjection]:
    return await get_service().list_harnesses(_owner(request), cursor=cursor, limit=limit)


@router.post("/harnesses", response={201: HarnessProjection})
async def create_harness(
    request: HttpRequest, body: CreateHarnessBody
) -> tuple[int, HarnessProjection]:
    result = await get_service().create_harness(
        _owner(request),
        name=body.name,
        configuration=body.configuration.to_domain(),
    )
    return 201, result


@router.get("/harnesses/{harness_id}", response=HarnessProjection)
async def get_harness(request: HttpRequest, harness_id: UUID) -> HarnessProjection:
    return await get_service().get_harness(_owner(request), harness_id)


@router.delete("/harnesses/{harness_id}", response={204: None})
async def delete_harness(request: HttpRequest, harness_id: UUID) -> tuple[int, None]:
    await get_service().delete_harness(_owner(request), harness_id)
    return 204, None


@router.post("/harnesses/{harness_id}/probe", response={200: HarnessProbeProjection})
async def probe_harness(request: HttpRequest, harness_id: UUID) -> HarnessProbeProjection:
    return await get_service().probe_harness(_owner(request), harness_id)


@router.get("/harnesses/{harness_id}/capabilities", response=HarnessProbeProjection)
async def harness_capabilities(request: HttpRequest, harness_id: UUID) -> HarnessProbeProjection:
    return await get_service().get_harness_capabilities(_owner(request), harness_id)


@router.get("/harnesses/{harness_id}/sandbox", response=SandboxStatus)
async def harness_sandbox(request: HttpRequest, harness_id: UUID) -> SandboxStatus:
    return await get_service().get_harness_sandbox(_owner(request), harness_id)


@router.post("/harnesses/{harness_id}/sandbox/prepare", response={202: SandboxStatus})
async def prepare_harness_sandbox(
    request: HttpRequest, harness_id: UUID
) -> tuple[int, SandboxStatus]:
    """Begin preparing the harness's sandbox and answer at once with its status;
    ``GET .../sandbox`` follows the preparation."""
    return 202, await get_service().prepare_harness_sandbox(_owner(request), harness_id)


@router.get("/harnesses/{harness_id}/models", response=list[HarnessModelInfo])
async def harness_models(request: HttpRequest, harness_id: UUID) -> list[HarnessModelInfo]:
    models = await get_service().get_harness_models(_owner(request), harness_id)
    return list(models)


@router.get("/harnesses/{harness_id}/modes", response=list[HarnessModeInfo])
async def harness_modes(request: HttpRequest, harness_id: UUID) -> list[HarnessModeInfo]:
    modes = await get_service().get_harness_modes(_owner(request), harness_id)
    return list(modes)


# ---------------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------------


@router.get("/conversations", response=Page[ConversationShell])
async def list_conversations(
    request: HttpRequest,
    cursor: str | None = None,
    limit: int = 50,
    include_archived: bool = True,
    ids: Query[list[UUID] | None] = None,
) -> Page[ConversationShell]:
    return await get_service().list_conversations(
        _owner(request),
        cursor=cursor,
        limit=limit,
        include_archived=include_archived,
        ids=ids,
    )


@router.post("/conversations", response={201: ConversationSnapshot})
async def create_conversation(
    request: HttpRequest, body: CreateConversationBody
) -> tuple[int, ConversationSnapshot]:
    snap = await get_service().create_conversation(
        _owner(request),
        body.harness_id,
        title=body.title,
        approval_subject=body.approval_subject,
    )
    return 201, snap


@router.post("/conversations/import", response={201: ConversationSnapshot})
async def import_transcript(
    request: HttpRequest, body: ImportTranscriptBody
) -> tuple[int, ConversationSnapshot]:
    snap = await get_service().import_transcript(
        _owner(request),
        body.harness_id,
        body.document,
        idempotency_key=request.headers.get("Idempotency-Key"),
    )
    return 201, snap


@router.get("/conversations/search", response=Page[ConversationSearchHit])
async def search_conversations(
    request: HttpRequest,
    q: str,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[ConversationSearchHit]:
    return await get_service().search_conversations(_owner(request), q, cursor=cursor, limit=limit)


# Registered before ``/conversations/{conversation_id}`` so "usage" is not read as an id.
@router.get("/conversations/usage", response=list[ConversationUsage])
async def conversation_usage(
    request: HttpRequest,
    ids: Query[list[UUID]],
) -> list[ConversationUsage]:
    """Turn counts and summed usage of the owner's conversations among ``ids``
    (at most 200); ids not owned or deleted are left out."""
    return list(await get_service().conversation_usage(_owner(request), ids))


@router.get("/conversations/{conversation_id}", response=ConversationSnapshot)
async def get_conversation(request: HttpRequest, conversation_id: UUID) -> ConversationSnapshot:
    return await get_service().get_conversation(_owner(request), conversation_id)


@router.post("/conversations/{conversation_id}/archive", response=ConversationSnapshot)
async def archive_conversation(request: HttpRequest, conversation_id: UUID) -> ConversationSnapshot:
    return await get_service().archive_conversation(_owner(request), conversation_id)


@router.post("/conversations/{conversation_id}/unarchive", response=ConversationSnapshot)
async def unarchive_conversation(
    request: HttpRequest, conversation_id: UUID
) -> ConversationSnapshot:
    return await get_service().unarchive_conversation(_owner(request), conversation_id)


@router.put("/conversations/{conversation_id}/title", response=ConversationSnapshot)
async def rename_conversation(
    request: HttpRequest, conversation_id: UUID, body: RenameConversationBody
) -> ConversationSnapshot:
    return await get_service().rename_conversation(
        _owner(request), conversation_id, title=body.title
    )


@router.post("/conversations/{conversation_id}/pin", response=ConversationSnapshot)
async def pin_conversation(request: HttpRequest, conversation_id: UUID) -> ConversationSnapshot:
    return await get_service().pin_conversation(_owner(request), conversation_id)


@router.post("/conversations/{conversation_id}/unpin", response=ConversationSnapshot)
async def unpin_conversation(request: HttpRequest, conversation_id: UUID) -> ConversationSnapshot:
    return await get_service().unpin_conversation(_owner(request), conversation_id)


@router.post("/conversations/{conversation_id}/snooze", response=ConversationSnapshot)
async def snooze_conversation(
    request: HttpRequest, conversation_id: UUID, body: SnoozeBody
) -> ConversationSnapshot:
    return await get_service().snooze_conversation(
        _owner(request), conversation_id, until=body.until
    )


@router.post("/conversations/{conversation_id}/unsnooze", response=ConversationSnapshot)
async def unsnooze_conversation(
    request: HttpRequest, conversation_id: UUID
) -> ConversationSnapshot:
    return await get_service().unsnooze_conversation(_owner(request), conversation_id)


@router.delete("/conversations/{conversation_id}", response={204: None})
async def soft_delete_conversation(request: HttpRequest, conversation_id: UUID) -> tuple[int, None]:
    await get_service().soft_delete_conversation(_owner(request), conversation_id)
    return 204, None


@router.put(
    "/conversations/{conversation_id}/retention-exemption",
    response=ConversationSnapshot,
)
async def set_retention_exemption(
    request: HttpRequest,
    conversation_id: UUID,
    body: RetentionExemptionBody,
) -> ConversationSnapshot:
    return await get_service().set_retention_exemption(
        _owner(request), conversation_id, exempt=body.exempt
    )


@router.post("/conversations/{conversation_id}/fork", response={201: ConversationSnapshot})
async def fork_conversation(
    request: HttpRequest, conversation_id: UUID, body: ForkConversationBody
) -> tuple[int, ConversationSnapshot]:
    """Fork the conversation: a new one on ``harness_id`` that begins with a
    copy of the turns that have ended, or of those up to ``through_turn_id``,
    and a fresh session told them. An ``Idempotency-Key`` makes a retry return
    the fork the first attempt made."""
    snap = await get_service().fork_conversation(
        _owner(request),
        conversation_id,
        body.harness_id,
        through_turn_id=body.through_turn_id,
        approval_subject=body.approval_subject,
        idempotency_key=request.headers.get("Idempotency-Key"),
    )
    return 201, snap


@router.get(
    "/conversations/{conversation_id}/transcript",
    response=TranscriptDocument,
)
async def export_transcript(request: HttpRequest, conversation_id: UUID) -> TranscriptDocument:
    return await get_service().export_transcript(_owner(request), conversation_id)


# ---------------------------------------------------------------------------
# Retention policy
# ---------------------------------------------------------------------------


@router.get("/retention", response=RetentionPolicyProjection)
async def get_retention_policy(request: HttpRequest) -> RetentionPolicyProjection:
    return await get_service().get_retention_policy(_owner(request))


@router.put("/retention", response=RetentionPolicyProjection)
async def replace_retention_policy(
    request: HttpRequest, body: RetentionPolicyBody
) -> RetentionPolicyProjection:
    return await get_service().replace_retention_policy(_owner(request), body.months)


@router.get("/retention/preview", response=RetentionPreviewProjection)
async def preview_retention(request: HttpRequest) -> RetentionPreviewProjection:
    return await get_service().preview_retention(_owner(request))


# ---------------------------------------------------------------------------
# History pages
# ---------------------------------------------------------------------------


@router.get("/conversations/{conversation_id}/turns", response=Page[TurnProjection])
async def page_turns(
    request: HttpRequest,
    conversation_id: UUID,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[TurnProjection]:
    return await get_service().page_turns(
        _owner(request), conversation_id, cursor=cursor, limit=limit
    )


@router.get("/conversations/{conversation_id}/turns/{turn_id}/model-calls", response=TurnModelCalls)
async def get_turn_model_calls(
    request: HttpRequest, conversation_id: UUID, turn_id: UUID
) -> TurnModelCalls:
    """What the turn's harness sent its model on each call, as its own records show."""
    return await get_service().get_turn_model_calls(_owner(request), conversation_id, turn_id)


@router.get(
    "/conversations/{conversation_id}/turns/{turn_id}/model-calls/{index}/sections",
    response=ModelCallSections,
)
async def get_model_call_sections(
    request: HttpRequest, conversation_id: UUID, turn_id: UUID, index: int
) -> ModelCallSections:
    """The full text of every section one model call of the turn sent."""
    return await get_service().get_model_call_sections(
        _owner(request), conversation_id, turn_id, index
    )


@router.post("/turns/query", response=TurnSummaries)
async def query_turns(request: HttpRequest, body: TurnSummaryQueryBody) -> TurnSummaries:
    """Read turns across the owner's conversations, newest first; changes no state."""
    return await get_service().query_turn_summaries(_owner(request), body)


@router.get("/conversations/{conversation_id}/messages", response=Page[MessageProjection])
async def page_messages(
    request: HttpRequest,
    conversation_id: UUID,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[MessageProjection]:
    return await get_service().page_messages(
        _owner(request), conversation_id, cursor=cursor, limit=limit
    )


@router.get("/conversations/{conversation_id}/tools", response=Page[ToolProjection])
async def page_tools(
    request: HttpRequest,
    conversation_id: UUID,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[ToolProjection]:
    return await get_service().page_tools(
        _owner(request), conversation_id, cursor=cursor, limit=limit
    )


@router.get("/conversations/{conversation_id}/plans", response=Page[PlanProjection])
async def page_plans(
    request: HttpRequest,
    conversation_id: UUID,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[PlanProjection]:
    return await get_service().page_plans(
        _owner(request), conversation_id, cursor=cursor, limit=limit
    )


@router.get("/conversations/{conversation_id}/activity", response=Page[ActivityProjection])
async def page_activity(
    request: HttpRequest,
    conversation_id: UUID,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[ActivityProjection]:
    return await get_service().page_activity(
        _owner(request), conversation_id, cursor=cursor, limit=limit
    )


# ---------------------------------------------------------------------------
# Turn control
# ---------------------------------------------------------------------------


@router.post("/conversations/{conversation_id}/turns", response={202: SubmitTurnResult})
async def submit_turn(
    request: HttpRequest,
    conversation_id: UUID,
    body: SubmitTurnBody,
) -> tuple[int, SubmitTurnResult]:
    result = await get_service().submit_turn(
        _owner(request),
        conversation_id,
        prompt=body.prompt,
        idempotency_key=request.headers.get("Idempotency-Key") or "",
        model=body.model,
    )
    return 202, result


@router.patch("/conversations/{conversation_id}/queued-prompt", response=ConversationSnapshot)
async def edit_queued_prompt(
    request: HttpRequest, conversation_id: UUID, body: EditQueuedPromptBody
) -> ConversationSnapshot:
    return await get_service().edit_queued_prompt(
        _owner(request), conversation_id, prompt=body.prompt
    )


@router.delete(
    "/conversations/{conversation_id}/queued-prompt",
    response={200: CommandProjection, 204: None},
)
async def cancel_queued_prompt(
    request: HttpRequest, conversation_id: UUID
) -> tuple[int, CommandProjection | None]:
    cmd = await get_service().cancel_queued_prompt(_owner(request), conversation_id)
    if cmd is None:
        return 204, None
    return 200, cmd


@router.post("/conversations/{conversation_id}/steer", response={202: CommandProjection})
async def steer(
    request: HttpRequest,
    conversation_id: UUID,
    body: SteerBody,
) -> tuple[int, CommandProjection]:
    cmd = await get_service().steer(
        _owner(request),
        conversation_id,
        prompt=body.prompt,
        idempotency_key=request.headers.get("Idempotency-Key") or "",
    )
    return 202, cmd


@router.post("/conversations/{conversation_id}/switch", response={202: CommandProjection})
async def switch_harness(
    request: HttpRequest,
    conversation_id: UUID,
    body: SwitchHarnessBody,
) -> tuple[int, CommandProjection]:
    cmd = await get_service().switch_harness(
        _owner(request),
        conversation_id,
        harness_id=body.harness_id,
        idempotency_key=request.headers.get("Idempotency-Key") or "",
    )
    return 202, cmd


@router.post(
    "/conversations/{conversation_id}/sandbox-policy/refresh",
    response={202: CommandProjection, 204: None},
)
async def refresh_sandbox_policy(
    request: HttpRequest, conversation_id: UUID
) -> tuple[int, CommandProjection | None]:
    """Switch an idle conversation onto its sandbox policy's latest revision;
    204 when it already runs that revision."""
    cmd = await get_service().refresh_sandbox_policy(
        _owner(request),
        conversation_id,
        idempotency_key=request.headers.get("Idempotency-Key") or "",
    )
    return (204, None) if cmd is None else (202, cmd)


@router.post("/conversations/{conversation_id}/interrupt", response={202: CommandProjection})
async def interrupt(request: HttpRequest, conversation_id: UUID) -> tuple[int, CommandProjection]:
    cmd = await get_service().interrupt(_owner(request), conversation_id)
    return 202, cmd


@router.post("/conversations/{conversation_id}/runtime/close", response={204: None})
async def close_runtime(
    request: HttpRequest, conversation_id: UUID, release_sandbox: bool = False
) -> tuple[int, None]:
    """Release the idle conversation's harness process; history is retained.

    ``?release_sandbox=true`` also stops the conversation's sandbox scope once
    no other runtime uses it: containers and network go, volumes stay.
    """
    await get_service().close_runtime(
        _owner(request), conversation_id, release_sandbox=release_sandbox
    )
    return 204, None


# ---------------------------------------------------------------------------
# Interactions
# ---------------------------------------------------------------------------


@router.get(
    "/conversations/{conversation_id}/interactions",
    response=Page[InteractionProjection],
)
async def list_interactions(
    request: HttpRequest,
    conversation_id: UUID,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[InteractionProjection]:
    return await get_service().list_pending_interactions(
        _owner(request), conversation_id, cursor=cursor, limit=limit
    )


@router.patch(
    "/conversations/{conversation_id}/interactions/{interaction_id}/draft",
    response=InteractionProjection,
)
async def update_interaction_draft(
    request: HttpRequest,
    conversation_id: UUID,
    interaction_id: UUID,
    body: InteractionDraftBody,
) -> InteractionProjection:
    return await get_service().update_interaction_draft(
        _owner(request),
        conversation_id,
        interaction_id,
        draft=body.draft,
    )


@router.post(
    "/conversations/{conversation_id}/interactions/{interaction_id}/resolve",
    response={202: CommandProjection},
)
async def resolve_interaction(
    request: HttpRequest,
    conversation_id: UUID,
    interaction_id: UUID,
    body: ResolveInteractionBody,
) -> tuple[int, CommandProjection]:
    owner = _owner(request)
    create_rule = None
    if body.create_rule is not None:
        create_rule = _rule_from_body(owner, body.create_rule)
    cmd = await get_service().resolve_interaction(
        owner,
        conversation_id,
        interaction_id,
        decision=body.decision,
        answers=body.answers,
        create_rule=create_rule,
    )
    return 202, cmd


# ---------------------------------------------------------------------------
# Approval rules and interaction audits
# ---------------------------------------------------------------------------


def _rule_from_body(
    principal_id: str,
    body: ApprovalRuleBody,
    *,
    rule_id: UUID | None = None,
) -> ApprovalRule:
    from datetime import UTC, datetime
    from uuid import uuid4

    now = datetime.now(UTC)
    return ApprovalRule(
        id=rule_id or uuid4(),
        principal_id=principal_id,
        decision=body.decision,
        scope=body.scope,
        matcher=body.matcher,
        created_at=now,
        updated_at=now,
    )


@router.get("/approval-rules", response=Page[ApprovalRuleProjection])
async def list_approval_rules(
    request: HttpRequest,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[ApprovalRuleProjection]:
    return await get_service().list_approval_rules(_owner(request), cursor=cursor, limit=limit)


@router.post("/approval-rules", response={201: ApprovalRuleProjection})
async def create_approval_rule(
    request: HttpRequest,
    body: ApprovalRuleBody,
) -> tuple[int, ApprovalRuleProjection]:
    owner = _owner(request)
    rule = _rule_from_body(owner, body)
    created = await get_service().create_approval_rule(owner, rule)
    return 201, created


@router.get("/approval-rules/{rule_id}", response=ApprovalRuleProjection)
async def get_approval_rule(request: HttpRequest, rule_id: UUID) -> ApprovalRuleProjection:
    return await get_service().get_approval_rule(_owner(request), rule_id)


@router.put("/approval-rules/{rule_id}", response=ApprovalRuleProjection)
async def replace_approval_rule(
    request: HttpRequest,
    rule_id: UUID,
    body: ApprovalRuleBody,
) -> ApprovalRuleProjection:
    owner = _owner(request)
    rule = _rule_from_body(owner, body, rule_id=rule_id)
    return await get_service().replace_approval_rule(owner, rule)


@router.delete("/approval-rules/{rule_id}", response={204: None})
async def delete_approval_rule(request: HttpRequest, rule_id: UUID) -> tuple[int, None]:
    await get_service().delete_approval_rule(_owner(request), rule_id)
    return 204, None


@router.get("/interaction-audits", response=Page[InteractionAuditProjection])
async def list_interaction_audits(
    request: HttpRequest,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[InteractionAuditProjection]:
    return await get_service().list_interaction_audits(_owner(request), cursor=cursor, limit=limit)


@router.get("/interaction-audits/{audit_id}", response=InteractionAuditProjection)
async def get_interaction_audit(request: HttpRequest, audit_id: UUID) -> InteractionAuditProjection:
    return await get_service().get_interaction_audit(_owner(request), audit_id)


# ---------------------------------------------------------------------------
# SSE
# ---------------------------------------------------------------------------


@router.get("/conversations/{conversation_id}/events")
async def conversation_events(request: HttpRequest, conversation_id: UUID) -> StreamingHttpResponse:
    owner_id = _owner(request)
    last_event_id = parse_last_event_id(request.headers.get("Last-Event-ID"))
    if request.headers.get("Last-Event-ID") is not None:
        get_observability().record_sse_reconnect()
    service = get_service()
    stream = await open_sse_stream(
        service,
        owner_id=owner_id,
        conversation_id=conversation_id,
        last_event_id=last_event_id,
    )
    response = StreamingHttpResponse(stream, content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response
