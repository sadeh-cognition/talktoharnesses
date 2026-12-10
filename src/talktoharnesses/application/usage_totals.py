"""Sum a conversation's per-turn usage into a ``ConversationUsage``."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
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


def _token_totals(rows: Iterable[TokenCounts]) -> TokenCounts:
    sums: dict[str, int | None] = dict.fromkeys(TOKEN_FIELDS)
    for row in rows:
        for field in TOKEN_FIELDS:
            value: int | None = getattr(row, field)
            if value is not None:
                sums[field] = (sums[field] or 0) + value
    return TokenCounts(**sums)


def _format_costs(costs: Mapping[str | None, Decimal]) -> tuple[CostTotal, ...]:
    return tuple(
        CostTotal(currency=currency, amount=format(amount, "f"))
        for currency, amount in sorted(
            costs.items(), key=lambda item: (item[0] is not None, item[0] or "")
        )
    )


def summarize_usage_parts(
    conversation_id: UUID,
    *,
    turns: int,
    first_turn_at: datetime | None,
    uncosted_sums: Mapping[str, int | None] | None = None,
    costed_rows: Iterable[tuple[str | None, str | None, Sequence[int | None]]] = (),
) -> ConversationUsage:
    """Sum usage from pre-aggregated uncosted token sums plus costed tuples.

    Each entry in ``costed_rows`` is ``(currency, cost_str, token_values)`` with
    ``token_values`` aligned to ``TOKEN_FIELDS``. Rows whose ``cost_str`` is not
    a finite decimal fall back into ``uncosted_tokens`` identically to
    ``summarize_conversation_usage``.
    """
    uncosted: dict[str, int | None] = {
        field: (uncosted_sums.get(field) if uncosted_sums else None) for field in TOKEN_FIELDS
    }
    totals: dict[str, int | None] = dict(uncosted)
    costs: dict[str | None, Decimal] = {}
    for currency, cost_str, token_values in costed_rows:
        parsed_cost = parse_cost(cost_str)
        for field, value in zip(TOKEN_FIELDS, token_values, strict=True):
            if value is not None:
                totals[field] = (totals[field] or 0) + int(value)
        if parsed_cost is None:
            for field, value in zip(TOKEN_FIELDS, token_values, strict=True):
                if value is not None:
                    uncosted[field] = (uncosted[field] or 0) + int(value)
        else:
            costs[currency] = costs.get(currency, Decimal(0)) + parsed_cost
    return ConversationUsage(
        conversation_id=conversation_id,
        turns=turns,
        first_turn_at=first_turn_at,
        tokens=TokenCounts(**totals),
        costs=_format_costs(costs),
        uncosted_tokens=TokenCounts(**uncosted),
    )


def summarize_conversation_usage(
    conversation_id: UUID,
    *,
    turns: int,
    first_turn_at: datetime | None,
    usage: Iterable[TurnUsageProjection],
) -> ConversationUsage:
    """Sum the usage rows of one conversation's turns.

    A row without a cost counts as uncosted; costs sum per currency, ordered
    by currency with no currency first.
    """
    rows = list(usage)
    costs: dict[str | None, Decimal] = {}
    uncosted: list[TurnUsageProjection] = []
    for row in rows:
        if row.cost is None:
            uncosted.append(row)
        else:
            costs[row.currency] = costs.get(row.currency, Decimal(0)) + row.cost
    return ConversationUsage(
        conversation_id=conversation_id,
        turns=turns,
        first_turn_at=first_turn_at,
        tokens=_token_totals(rows),
        costs=_format_costs(costs),
        uncosted_tokens=_token_totals(uncosted),
    )
