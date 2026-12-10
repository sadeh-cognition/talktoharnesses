"""Sum a conversation's per-turn usage into a ``ConversationUsage``."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from talktoharnesses.domain.models import TokenCounts, TurnUsageProjection
from talktoharnesses.domain.turn_summaries import ConversationUsage, CostTotal

TOKEN_FIELDS = tuple(TokenCounts.model_fields)


def parse_cost(value: str | None) -> Decimal | None:
    """The stored decimal cost string, or None when unset or not a finite decimal."""
    if value is None:
        return None
    try:
        cost = Decimal(value)
    except (InvalidOperation, ValueError):
        return None
    return cost if cost.is_finite() else None


def summarize_conversation_usage(
    conversation_id: UUID,
    *,
    turns: int,
    first_turn_at: datetime | None,
    usage: Iterable[TurnUsageProjection] = (),
    uncosted_sums: Mapping[str, int | None] | None = None,
) -> ConversationUsage:
    """Sum the usage rows of one conversation's turns.

    A row without a cost counts as uncosted; costs sum per currency, ordered
    by currency with no currency first. Callers that already aggregated
    uncosted rows in SQL can pass their per-field sums via ``uncosted_sums``.
    """
    uncosted: dict[str, int | None] = {
        field: (uncosted_sums.get(field) if uncosted_sums else None) for field in TOKEN_FIELDS
    }
    totals: dict[str, int | None] = dict(uncosted)
    costs: dict[str | None, Decimal] = {}
    for row in usage:
        for field in TOKEN_FIELDS:
            value: int | None = getattr(row, field)
            if value is not None:
                totals[field] = (totals[field] or 0) + value
                if row.cost is None:
                    uncosted[field] = (uncosted[field] or 0) + value
        if row.cost is not None:
            costs[row.currency] = costs.get(row.currency, Decimal(0)) + row.cost
    return ConversationUsage(
        conversation_id=conversation_id,
        turns=turns,
        first_turn_at=first_turn_at,
        tokens=TokenCounts(**totals),
        costs=tuple(
            CostTotal(currency=currency, amount=format(amount, "f"))
            for currency, amount in sorted(
                costs.items(), key=lambda item: (item[0] is not None, item[0] or "")
            )
        ),
        uncosted_tokens=TokenCounts(**uncosted),
    )
