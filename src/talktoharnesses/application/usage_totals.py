"""Sum a conversation's per-turn usage into a ``ConversationUsage``."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from talktoharnesses.domain.models import (
    ConversationUsage,
    CostTotal,
    TokenTotals,
    TurnUsageProjection,
)

TOKEN_FIELDS = ("input_tokens", "output_tokens", "total_tokens", "cached_input_tokens")


def parse_cost(value: str | None) -> Decimal | None:
    """The stored decimal cost string, or None when unset or not a finite decimal."""
    if value is None:
        return None
    try:
        cost = Decimal(value)
    except (InvalidOperation, ValueError):
        return None
    return cost if cost.is_finite() else None


def _token_totals(rows: Iterable[TurnUsageProjection]) -> TokenTotals:
    sums: dict[str, int | None] = dict.fromkeys(TOKEN_FIELDS)
    for row in rows:
        for field in TOKEN_FIELDS:
            value: int | None = getattr(row, field)
            if value is not None:
                sums[field] = (sums[field] or 0) + value
    return TokenTotals(**sums)


def summarize_conversation_usage(
    conversation_id: UUID,
    *,
    turns: int,
    first_turn_at: datetime | None,
    last_turn_at: datetime | None,
    usage: Iterable[TurnUsageProjection],
) -> ConversationUsage:
    """Sum the usage rows of one conversation's turns.

    A row whose cost is unset or does not parse counts as uncosted; costs sum
    per currency, ordered by currency with no currency first.
    """
    rows = list(usage)
    costs: dict[str | None, Decimal] = {}
    uncosted: list[TurnUsageProjection] = []
    for row in rows:
        cost = parse_cost(row.cost)
        if cost is None:
            uncosted.append(row)
        else:
            costs[row.currency] = costs.get(row.currency, Decimal(0)) + cost
    return ConversationUsage(
        conversation_id=conversation_id,
        turns=turns,
        first_turn_at=first_turn_at,
        last_turn_at=last_turn_at,
        reported_turns=len(rows),
        tokens=_token_totals(rows),
        costs=tuple(
            CostTotal(currency=currency, amount=format(amount, "f"))
            for currency, amount in sorted(
                costs.items(), key=lambda item: (item[0] is not None, item[0] or "")
            )
        ),
        uncosted_tokens=_token_totals(uncosted),
    )
