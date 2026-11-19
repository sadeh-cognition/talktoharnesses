"""The split service HTTP surface — identical across all harness splits.

Request bodies are strict frozen tth-types models, so routes validate the raw
JSON body directly (JSON-mode validation accepts UUID/datetime strings where
python-mode strict validation would not).
"""

from __future__ import annotations

from functools import partial
from importlib.metadata import version as package_version
from uuid import UUID

from django.http import HttpRequest, StreamingHttpResponse
from ninja import NinjaAPI, Router
from tth_types.adapter import SteerRequest, TurnRequest, read_model_calls
from tth_types.harness import InteractionAnswer
from tth_types.model_calls import TurnModelCallsReport
from tth_types.split_api import (
    CreateSessionRequest,
    ProbeRequest,
    ProbeResponse,
    SessionCreated,
    SplitHealth,
    SteerResult,
    TerminateRequest,
)

from tth_claude import __version__ as split_version
from tth_claude.auth import SplitTokenAuth
from tth_claude.errors import register_exception_handlers
from tth_claude.service import KIND, create_session, probe
from tth_claude.sessions import get_session_store
from tth_claude.sse import stream_frames

api = NinjaAPI(auth=SplitTokenAuth(), docs_url=None, openapi_url=None)
register_exception_handlers(api)

router = Router()


@router.get("/health", auth=None, response=SplitHealth)
def health(request: HttpRequest) -> SplitHealth:
    return SplitHealth(
        kind=KIND,
        split_version=split_version,
        tth_types_version=package_version("tth-types"),
        sessions=len(get_session_store()),
    )


@router.post("/probe", response=ProbeResponse)
async def probe_route(request: HttpRequest) -> ProbeResponse:
    body = ProbeRequest.model_validate_json(request.body)
    return await probe(body)


@router.post("/sessions", response={201: SessionCreated})
async def create_session_route(request: HttpRequest) -> tuple[int, SessionCreated]:
    body = CreateSessionRequest.model_validate_json(request.body)
    return 201, await create_session(body)


@router.get("/sessions/{session_id}/events")
async def session_events(
    request: HttpRequest, session_id: UUID, after: int | None = None
) -> StreamingHttpResponse:
    """Stream the session's frames; ``after`` reattaches and replays from a frame id."""
    store = get_session_store()
    entry, replay = store.attach_stream(session_id, after=after)
    response = StreamingHttpResponse(
        stream_frames(entry, partial(store.release_stream, session_id), replay=replay),
        content_type="text/event-stream",
    )
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


@router.post("/sessions/{session_id}/turns", response={204: None})
async def submit_turn(request: HttpRequest, session_id: UUID) -> tuple[int, None]:
    body = TurnRequest.model_validate_json(request.body)
    entry = get_session_store().get(session_id)
    await entry.adapter.submit(entry.session, body)
    return 204, None


@router.post("/sessions/{session_id}/steer", response=SteerResult)
async def steer_turn(request: HttpRequest, session_id: UUID) -> SteerResult:
    body = SteerRequest.model_validate_json(request.body)
    entry = get_session_store().get(session_id)
    accepted = await entry.adapter.steer(entry.session, body)
    return SteerResult(accepted=accepted)


@router.post("/sessions/{session_id}/interrupt", response={204: None})
async def interrupt_session(request: HttpRequest, session_id: UUID) -> tuple[int, None]:
    entry = get_session_store().get(session_id)
    await entry.adapter.interrupt(entry.session)
    return 204, None


@router.post("/sessions/{session_id}/answers", response={204: None})
async def answer_interaction(request: HttpRequest, session_id: UUID) -> tuple[int, None]:
    body = InteractionAnswer.model_validate_json(request.body)
    entry = get_session_store().get(session_id)
    await entry.answer_interaction(body)
    return 204, None


@router.get("/sessions/{session_id}/turns/{turn_id}/model-calls", response=TurnModelCallsReport)
async def turn_model_calls(
    request: HttpRequest, session_id: UUID, turn_id: UUID
) -> TurnModelCallsReport:
    """What the harness sent its model on each call of an ended turn, read
    from its own records; NOT_RECORDED for an adapter that reads none."""
    entry = get_session_store().get(session_id)
    return await read_model_calls(entry.adapter, entry.session, turn_id)


@router.delete("/sessions/{session_id}", response={204: None})
async def close_session(request: HttpRequest, session_id: UUID) -> tuple[int, None]:
    store = get_session_store()
    store.get(session_id)
    await store.close(session_id, reason="closed")
    return 204, None


@router.post("/sessions/{session_id}/terminate", response={204: None})
async def terminate_session(request: HttpRequest, session_id: UUID) -> tuple[int, None]:
    if request.body:
        TerminateRequest.model_validate_json(request.body)
    store = get_session_store()
    store.get(session_id)
    # SDK-managed harness: no supervised process; terminate collapses to close.
    await store.close(session_id, reason="terminated")
    return 204, None


api.add_router("/v1", router)
