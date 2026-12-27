"""Strict adapter-owned Claude Agent SDK message schemas."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

_STRICT = ConfigDict(extra="forbid", frozen=True)


# Content blocks are parsed strictly: a malformed or unknown block is
# rejected, never defaulted. Fields the CLI adds to a block (``citations``,
# ``signature``, ``caller``) are not ours to consume and are ignored.
_BLOCK = ConfigDict(extra="ignore", frozen=True, strict=True)


class ClaudeTextBlock(BaseModel):
    model_config = _BLOCK

    type: Literal["text"] = "text"
    text: str


class ClaudeThinkingBlock(BaseModel):
    model_config = _BLOCK

    type: Literal["thinking"] = "thinking"
    thinking: str


class ClaudeToolUseBlock(BaseModel):
    model_config = _BLOCK

    type: Literal["tool_use"] = "tool_use"
    id: str
    name: str
    input: dict[str, Any]


class ClaudeToolResultBlock(BaseModel):
    model_config = _BLOCK

    type: Literal["tool_result"] = "tool_result"
    tool_use_id: str
    content: str | list[dict[str, Any]] | None = None
    is_error: bool | None = None

    @property
    def text(self) -> str | None:
        """The textual output; structured content (such as images) has none."""
        return self.content if isinstance(self.content, str) else None


ClaudeContentBlock = Annotated[
    ClaudeTextBlock | ClaudeThinkingBlock | ClaudeToolUseBlock | ClaudeToolResultBlock,
    Field(discriminator="type"),
]


class ClaudeSystemMessage(BaseModel):
    model_config = _STRICT

    type: Literal["system"] = "system"
    subtype: str
    data: dict[str, Any] = Field(default_factory=dict)
    session_id: str | None = None


class ClaudeAssistantMessage(BaseModel):
    model_config = _STRICT

    type: Literal["assistant"] = "assistant"
    content: list[ClaudeContentBlock]
    model: str = ""
    parent_tool_use_id: str | None = None
    session_id: str | None = None
    message_id: str | None = None
    # What this one API request spent; the turn's total is the sum of them,
    # and the terminal result reports it authoritatively.
    usage: dict[str, Any] | None = None
    # Error code Claude CLI attaches to synthetic error assistant messages
    # (for example ``rate_limit``, ``billing_error``, ``server_error``).
    error: str | None = None


class ClaudeUserMessage(BaseModel):
    model_config = _STRICT

    type: Literal["user"] = "user"
    content: list[ClaudeContentBlock] | str = ""
    session_id: str | None = None


class ClaudeResultMessage(BaseModel):
    model_config = _STRICT

    type: Literal["result"] = "result"
    subtype: str
    session_id: str
    is_error: bool = False
    duration_ms: int = 0
    duration_api_ms: int = 0
    num_turns: int = 0
    stop_reason: str | None = None
    total_cost_usd: float | None = None
    usage: dict[str, Any] | None = None
    model_usage: dict[str, Any] | None = None
    result: str | None = None
    errors: list[str] | None = None
    # The HTTP status the provider answered the turn's last request with,
    # when that answer ended the turn (404 for a model it does not serve).
    api_error_status: int | None = None
    # Who sent the user message this native turn ran for: absent, or
    # ``{"kind": "human"}``, for a message the adapter sent; another kind
    # (``task-notification``, ...) for one the CLI injected itself.
    origin: dict[str, Any] | None = None
    # The uuids of the user messages this native turn took in: those that
    # started it, then any handed over while it ran, 64 at most. Some error
    # results name only the last of them, in the singular field.
    user_message_uuids: list[str] | None = None
    user_message_uuid: str | None = None

    @property
    def took_in(self) -> frozenset[str]:
        """The user messages the result names as taken in by its native turn, if any."""
        if self.user_message_uuids:
            return frozenset(self.user_message_uuids)
        return frozenset({self.user_message_uuid} if self.user_message_uuid else ())

    @property
    def injected(self) -> bool:
        """Whether a message the CLI injected itself started this native turn.

        It may still have taken in, and answered, one the adapter sent.
        """
        return self.origin is not None and self.origin.get("kind") != "human"


class ClaudeCommandLifecycle(BaseModel):
    """The CLI's report on one user message it was sent (``command_lifecycle``).

    ``command_uuid`` is the uuid the message was sent with. The CLI reports
    ``queued``, ``started`` (handed to the model, mid-turn or as a native turn
    of its own) and the states that end the message (see ``ended``). A message
    that started a native turn ends after that turn's result; one handed over
    mid-turn ends just before it. No step is certain: a message may end
    without having been queued or started, and one whose native turn crashes
    may never be reported ended. Fields the CLI adds later are ignored: only
    these two decide anything.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    type: Literal["command_lifecycle"] = "command_lifecycle"
    command_uuid: str
    state: str

    @property
    def ended(self) -> bool:
        """Whether the CLI is done with the message."""
        return self.state in {"completed", "cancelled", "discarded", "refused"}


# The steps of the assistant message the model is writing (``stream_event``).
# The CLI forwards each raw API stream event while a request runs. The steps
# kept are the ones a text or thinking block streams through, each block named
# by its ``index`` in the message. The complete ``assistant`` message follows
# and is authoritative.
_STEP = ConfigDict(extra="forbid", frozen=True, strict=True)
ClaudeStreamedBlock = Literal["text", "thinking"]


class ClaudeMessageStart(BaseModel):
    """A request's message starts: the id its complete message will carry."""

    model_config = _STEP

    type: Literal["stream_event"] = "stream_event"
    step: Literal["message_start"] = "message_start"
    message_id: str | None
    model: str


class ClaudeBlockStart(BaseModel):
    """A text or thinking block starts, possibly with text its deltas append to."""

    model_config = _STEP

    type: Literal["stream_event"] = "stream_event"
    step: Literal["block_start"] = "block_start"
    index: int
    block: ClaudeStreamedBlock
    text: str


class ClaudeBlockDelta(BaseModel):
    """The next piece of a block's text."""

    model_config = _STEP

    type: Literal["stream_event"] = "stream_event"
    step: Literal["block_delta"] = "block_delta"
    index: int
    block: ClaudeStreamedBlock
    text: str


class ClaudeBlockStop(BaseModel):
    """A block ends: it streams no more text."""

    model_config = _STEP

    type: Literal["stream_event"] = "stream_event"
    step: Literal["block_stop"] = "block_stop"
    index: int


ClaudeStreamEvent = ClaudeMessageStart | ClaudeBlockStart | ClaudeBlockDelta | ClaudeBlockStop
_STREAM_EVENT: TypeAdapter[ClaudeStreamEvent] = TypeAdapter(
    Annotated[ClaudeStreamEvent, Field(discriminator="step")]
)


def parse_stream_event(raw: dict[str, Any]) -> ClaudeStreamEvent:
    """The stream step ``raw`` describes, by its ``step``."""
    return _STREAM_EVENT.validate_python(raw)


ClaudeMessage = (
    ClaudeSystemMessage
    | ClaudeAssistantMessage
    | ClaudeUserMessage
    | ClaudeResultMessage
    | ClaudeStreamEvent
)


def parse_claude_message(raw: dict[str, Any]) -> ClaudeMessage:
    msg_type = raw.get("type")
    if msg_type == "system":
        return ClaudeSystemMessage.model_validate(raw)
    if msg_type == "assistant":
        return ClaudeAssistantMessage.model_validate(raw)
    if msg_type == "user":
        return ClaudeUserMessage.model_validate(raw)
    if msg_type == "result":
        return ClaudeResultMessage.model_validate(raw)
    if msg_type == "stream_event":
        return parse_stream_event(raw)
    raise ValueError(f"unsupported claude message type: {msg_type!r}")
