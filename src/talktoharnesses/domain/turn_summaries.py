"""Turn summaries across conversations and per-conversation usage totals."""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from talktoharnesses.domain._base import FROZEN, UtcDateTime
from talktoharnesses.domain.enums import HarnessKind, TurnStatus
from talktoharnesses.domain.models import TokenCounts, TurnUsageProjection

TURN_SUMMARY_PROMPT_CHARS = 500
MAX_TURN_QUERY_CONVERSATIONS = 1000


class TurnSummary(BaseModel):
    """One turn across conversations, with its prompt, tool count and usage."""

    model_config = FROZEN

    id: UUID
    conversation_id: UUID
    status: TurnStatus
    created_at: UtcDateTime
    started_at: UtcDateTime | None = None
    completed_at: UtcDateTime | None = None
    # The conversation's title, as its shell names it.
    conversation_title: str
    # The turn's user message text, cut to TURN_SUMMARY_PROMPT_CHARS.
    prompt: str = ""
    tool_calls: int = 0
    usage: TurnUsageProjection | None = None
    # The conversation's current harness kind and model.
    harness_kind: HarnessKind | None = None
    model: str | None = None


class TurnSummaries(BaseModel):
    model_config = FROZEN

    items: tuple[TurnSummary, ...] = ()
    has_more: bool = False


class TurnSummaryQuery(BaseModel):
    """Filter and keyset for turns across the owner's conversations, at most
    ``MAX_TURN_QUERY_CONVERSATIONS`` of them.

    Turns are ordered ``created_at DESC, id DESC``. ``before`` with
    ``before_id`` continues after that turn; ``before`` alone keeps turns
    created strictly earlier. An empty filter list matches nothing. ``text``
    matches the turn's message, ignoring case; with ``text_before`` it
    matches only the message's part before that marker's first occurrence,
    leaving out context the client appended after it.
    """

    model_config = FROZEN

    conversation_ids: tuple[UUID, ...] = Field(min_length=1)
    before: UtcDateTime | None = None
    before_id: UUID | None = None
    since: UtcDateTime | None = None
    statuses: tuple[TurnStatus, ...] | None = None
    harness_kinds: tuple[HarnessKind, ...] | None = None
    text: str | None = None
    text_before: str | None = None
    limit: int = 50

    @model_validator(mode="after")
    def _before_id_needs_before(self) -> TurnSummaryQuery:
        if self.before_id is not None and self.before is None:
            raise ValueError("before_id requires before")
        return self


class CostTotal(BaseModel):
    model_config = FROZEN

    currency: str | None = None
    # Decimal sum as a plain decimal string (no exponent).
    amount: str


class ConversationUsage(BaseModel):
    """A conversation's turn count and summed usage."""

    model_config = FROZEN

    conversation_id: UUID
    turns: int
    first_turn_at: UtcDateTime | None = None
    # Token sums over the turns with a usage row; a field is None when no
    # such turn reported it.
    tokens: TokenCounts
    # Cost per currency over usage rows with a cost, ordered by currency.
    costs: tuple[CostTotal, ...] = ()
    # Tokens of usage rows without a cost, for a caller to price.
    uncosted_tokens: TokenCounts
