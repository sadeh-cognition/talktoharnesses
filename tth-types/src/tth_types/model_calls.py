"""What a harness sent its model on each model call of a turn.

A harness assembles every model request itself: its own instructions, its
tool definitions, the rules files it loads, the conversation so far and each
tool's output. TalkToHarnesses never sees those requests; where a harness
records them in its own session files, its adapter reads them back after the
turn and reports them here, in one shape for every harness.

A request is a sequence of **sections** (one instruction block, the tool
definitions, one message, one tool call or its output). Most of a request is
what the previous request already sent, so a section is identified by its
``digest`` and kept once per conversation; each call names the digests it
sent, in order. A section's ``first_turn_id`` and ``first_call_index`` say
which call of the conversation sent it first, so a reader can tell what each
call repeated from what it sent new.

Two answers share one envelope (a status, a reason, and the calls exactly
when the status is RECORDED): a split's adapter reports a turn's calls with
every section's text (:class:`TurnModelCallsReport`); TalkToHarnesses serves
them with each section's length and first call instead
(:class:`TurnModelCalls`), and one call's section texts on their own request
(:class:`ModelCallSections`), so reading a turn's calls does not carry the
whole conversation's text.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from enum import StrEnum

from pydantic import BaseModel, Field, model_validator

from tth_types.base import FROZEN, TurnId, UtcDateTime

__all__ = [
    "ModelCall",
    "ModelCallSections",
    "ModelCallUsage",
    "PromptSection",
    "PromptSectionHead",
    "PromptSectionKind",
    "RecordedModelCalls",
    "RecordedPromptSection",
    "TurnModelCalls",
    "TurnModelCallsCapture",
    "TurnModelCallsReport",
    "TurnModelCallsStatus",
    "section_digest",
]


class PromptSectionKind(StrEnum):
    """What part of a model request a section is."""

    # The harness's own system or base instructions.
    INSTRUCTIONS = "instructions"
    # The tool definitions offered to the model.
    TOOLS = "tools"
    # A message of the conversation (system, developer, user or assistant),
    # including the rules files and context the harness injects as messages.
    MESSAGE = "message"
    # A tool call the model made.
    TOOL_CALL = "tool_call"
    # A tool's output, sent back to the model.
    TOOL_OUTPUT = "tool_output"
    # The model's earlier reasoning, sent back to it.
    REASONING = "reasoning"
    # Anything else the harness sent.
    OTHER = "other"


def section_digest(kind: PromptSectionKind, role: str | None, text: str) -> str:
    """A section's identity: the SHA-256 of its kind, role and text, in hex."""
    material = "\x00".join((kind.value, role or "", text))
    return hashlib.sha256(material.encode()).hexdigest()


class PromptSectionHead(BaseModel):
    """What a section is, without its text."""

    model_config = FROZEN

    digest: str
    kind: PromptSectionKind
    # The role the harness sent it under (``system``, ``developer``, ``user``,
    # ``assistant``, ``tool``), where the request has roles.
    role: str | None = None
    # A short label: "Base instructions", "Tools", "AGENTS.md", "User
    # message", the called tool's name.
    title: str


class PromptSection(PromptSectionHead):
    """One part of a model request, exactly as the harness sent it."""

    # The text as sent; tool definitions and tool calls as JSON.
    text: str


class RecordedPromptSection(PromptSectionHead):
    """A section as TalkToHarnesses keeps it for a conversation: its length,
    and the call of the conversation that sent it first."""

    characters: int = Field(ge=0)
    first_turn_id: TurnId
    first_call_index: int = Field(ge=0)


class ModelCallUsage(BaseModel):
    """What one model call spent, as the provider reported it."""

    model_config = FROZEN

    input_tokens: int | None = None
    # Of ``input_tokens``, those read from the provider's prompt cache.
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_output_tokens: int | None = None
    total_tokens: int | None = None


class ModelCall(BaseModel):
    """One model call of a turn."""

    model_config = FROZEN

    # The call's order within the turn, from 0.
    index: int = Field(ge=0)
    # The provider's id of the response, where recorded.
    response_id: str | None = None
    model: str | None = None
    # When the request was complete (its last input section was recorded),
    # and when its response was.
    sent_at: UtcDateTime | None = None
    completed_at: UtcDateTime | None = None
    # The digests of the sections the call sent, in the order sent.
    input: tuple[str, ...]
    usage: ModelCallUsage | None = None


def _require_listed(calls: Iterable[ModelCall], sections: Iterable[PromptSectionHead]) -> None:
    listed = {section.digest for section in sections}
    if any(digest not in listed for call in calls for digest in call.input):
        msg = "every section a call sent must be listed"
        raise ValueError(msg)


class TurnModelCallsCapture(BaseModel):
    """A turn's model calls, as a split's adapter read them from the harness's
    own records: every call, and every section any of them sent, once each."""

    model_config = FROZEN

    turn_id: TurnId
    calls: tuple[ModelCall, ...]
    sections: tuple[PromptSection, ...]
    # Parts of a request this harness's records leave out (Claude Code, say,
    # records no system prompt or tool definitions), so a reader can say so
    # instead of implying the request held only what is listed.
    unrecorded: tuple[PromptSectionKind, ...] = ()

    @model_validator(mode="after")
    def _sections_listed(self) -> TurnModelCallsCapture:
        _require_listed(self.calls, self.sections)
        return self


class RecordedModelCalls(BaseModel):
    """A turn's model calls as TalkToHarnesses serves them: every call, and
    every section they sent once each, in the order first sent."""

    model_config = FROZEN

    calls: tuple[ModelCall, ...]
    sections: tuple[RecordedPromptSection, ...]
    unrecorded: tuple[PromptSectionKind, ...] = ()

    @model_validator(mode="after")
    def _sections_listed(self) -> RecordedModelCalls:
        _require_listed(self.calls, self.sections)
        return self


class TurnModelCallsStatus(StrEnum):
    # The turn's calls were read from the harness's records.
    RECORDED = "recorded"
    # This harness keeps no records TalkToHarnesses can read the calls from.
    NOT_RECORDED = "not_recorded"
    # The harness could have recorded them, but they were not read: the turn
    # is still running, or it ended before they could be.
    UNAVAILABLE = "unavailable"


def _require_capture_iff_recorded(status: TurnModelCallsStatus, capture: object) -> None:
    if (status is TurnModelCallsStatus.RECORDED) != (capture is not None):
        msg = "a capture comes with, and only with, a recorded status"
        raise ValueError(msg)


class TurnModelCallsReport(BaseModel):
    """A split's answer for one turn's model calls
    (``GET /v1/sessions/{sid}/turns/{turn_id}/model-calls``), as an adapter
    that reads them (``tth_types.adapter.ModelCallReader``) returns it: the
    capture when the calls were read, or why they were not."""

    model_config = FROZEN

    status: TurnModelCallsStatus
    # Set exactly when ``status`` is RECORDED.
    capture: TurnModelCallsCapture | None = None
    # Why the calls are not recorded or unavailable, for a person to read.
    reason: str | None = None

    @model_validator(mode="after")
    def _capture_when_recorded(self) -> TurnModelCallsReport:
        _require_capture_iff_recorded(self.status, self.capture)
        return self


class TurnModelCalls(BaseModel):
    """``GET /api/v1/conversations/{id}/turns/{turn_id}/model-calls``: the
    turn's model calls when they were recorded, or why they were not."""

    model_config = FROZEN

    turn_id: TurnId
    status: TurnModelCallsStatus
    # Set exactly when ``status`` is RECORDED.
    capture: RecordedModelCalls | None = None
    # Why the calls are not recorded or unavailable, for a person to read.
    reason: str | None = None

    @model_validator(mode="after")
    def _capture_when_recorded(self) -> TurnModelCalls:
        _require_capture_iff_recorded(self.status, self.capture)
        return self


class ModelCallSections(BaseModel):
    """``GET /api/v1/conversations/{id}/turns/{turn_id}/model-calls/{index}/sections``:
    the text of every section one recorded call sent, once each, in the order
    it first sent them."""

    model_config = FROZEN

    turn_id: TurnId
    index: int = Field(ge=0)
    sections: tuple[PromptSection, ...]
