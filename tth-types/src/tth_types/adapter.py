"""Fixed harness adapter contract — provider-specific types must not leak."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, Field

from tth_types.base import FROZEN
from tth_types.enums import HarnessKind
from tth_types.events import HarnessEvent, InteractionRequestedPayload
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    InteractionAnswer,
    LaunchSnapshot,
    WorkspaceGrant,
)
from tth_types.model_calls import TurnModelCallsReport, TurnModelCallsStatus
from tth_types.usage import SessionUsageTotals


class StartSessionRequest(BaseModel):
    model_config = FROZEN

    conversation_id: UUID
    binding_id: UUID
    configuration: HarnessConfiguration
    launch: LaunchSnapshot
    # What the session's sandbox policy lets it write; None without a policy.
    workspace_grant: WorkspaceGrant | None = None


class ResumeSessionRequest(BaseModel):
    model_config = FROZEN

    conversation_id: UUID
    binding_id: UUID
    configuration: HarnessConfiguration
    native_session_id: str
    launch: LaunchSnapshot
    # The session's own model, as the adapter reported it when the session last
    # started or resumed (``HarnessSession.session_model``). A turn that names
    # no model switches back to it, whatever override the session was left on.
    session_model: str | None = None
    # What the session's sandbox policy lets it write; None without a policy.
    workspace_grant: WorkspaceGrant | None = None
    # Cumulative per-turn usage and cost recorded on this native session before
    # resume; None when nothing has been recorded yet.
    session_usage: SessionUsageTotals | None = None


class TurnRequest(BaseModel):
    model_config = FROZEN

    turn_id: UUID
    command_id: UUID | None = None
    prompt: str
    model: str | None = None


class SteerRequest(BaseModel):
    model_config = FROZEN

    turn_id: UUID
    command_id: UUID | None = None
    prompt: str


class HarnessSession(BaseModel):
    """Opaque session handle with no live process/SDK objects."""

    model_config = FROZEN

    conversation_id: UUID
    binding_id: UUID
    kind: HarnessKind
    native_session_id: str | None = None
    model: str | None = None
    mode: str | None = None
    effort: str | None = None
    # The model a turn that names none runs on, as the provider reports it (the
    # configured model may be an alias); None where the adapter does not track
    # it. The proxy records it and passes it back on resume.
    session_model: str | None = None
    metadata: dict[str, str] = Field(default_factory=dict)


class HarnessInteractionRequest(BaseModel):
    """Private adapter envelope for canonical requests and native correlation."""

    model_config = FROZEN

    payload: InteractionRequestedPayload
    provider_correlation: dict[str, str] = Field(default_factory=dict)


class HarnessAdapter(Protocol):
    """Asynchronous provider adapter. Methods are fixed for all harnesses."""

    kind: HarnessKind

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities: ...

    async def start(self, request: StartSessionRequest) -> HarnessSession: ...

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession: ...

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None: ...

    async def steer(self, session: HarnessSession, request: SteerRequest) -> bool: ...

    async def interrupt(self, session: HarnessSession) -> None: ...

    async def answer_interaction(
        self,
        session: HarnessSession,
        answer: InteractionAnswer,
    ) -> None: ...

    def events(
        self,
        session: HarnessSession,
    ) -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
        """Stream normalized harness events until the session ends."""
        ...

    async def close(self, session: HarnessSession) -> None: ...


@runtime_checkable
class ModelCallReader(Protocol):
    """Optional adapter capability: what the harness sent its model on each
    model call of a turn, read back from the harness's own session records.

    An adapter without it answers every turn as NOT_RECORDED. One with it
    answers RECORDED with the capture, NOT_RECORDED when the harness kept no
    records of this session, or UNAVAILABLE when the records could not be
    read (the turn is not one this session ran, or the records never showed
    the turn ending). Called once the turn has ended; it may wait briefly for
    records the harness writes late.
    """

    async def turn_model_calls(
        self, session: HarnessSession, turn_id: UUID
    ) -> TurnModelCallsReport: ...


NOT_READ_REASON = "TalkToHarnesses does not read this harness's model requests."


async def read_model_calls(
    adapter: object, session: HarnessSession, turn_id: UUID
) -> TurnModelCallsReport:
    """``adapter``'s answer for an ended turn's model calls: NOT_RECORDED for
    an adapter without :class:`ModelCallReader`."""
    if not isinstance(adapter, ModelCallReader):
        return TurnModelCallsReport(
            status=TurnModelCallsStatus.NOT_RECORDED, reason=NOT_READ_REASON
        )
    return await adapter.turn_model_calls(session, turn_id)
