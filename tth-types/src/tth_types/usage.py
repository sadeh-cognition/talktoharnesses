"""The turn-usage accumulator that produces the canonical usage payload.

A ``usage_updated`` payload reports the turn's totals so far, never the
increment since the previous payload, so a consumer replaces what the same turn
reported before it rather than adding successive payloads together. Providers
report on their own terms: some send what each request spent, some send the
turn's own figures, some send both. Turning either shape into the one canonical
meaning is the same machine every time, so it lives here, beside the payload it
produces, and each adapter keeps only its wire-shape mapping.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import Literal, TypedDict
from uuid import UUID

from pydantic import BaseModel, Field

from tth_types.base import FROZEN
from tth_types.events import CostUpdatedPayload, UsageUpdatedPayload

__all__ = [
    "SessionUsageBaseline",
    "SessionUsageTotals",
    "TurnUsage",
    "UsageFields",
    "add_session_usage",
    "input_with_cache_reads",
]


class UsageFields(TypedDict, total=False):
    """The canonical usage fields, for an adapter that assembles them before reporting.

    They mean what they mean on ``UsageUpdatedPayload``: ``input_tokens``
    includes the cached input and ``cached_input_tokens`` is the part of it
    served from cache.
    """

    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    cached_input_tokens: int | None


_TokenField = Literal[
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_input_tokens",
]
_TOKEN_FIELDS: tuple[_TokenField, ...] = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_input_tokens",
)


_TokenCounts = dict[_TokenField, int]


def _to_usage_fields(counts: Mapping[_TokenField, int]) -> UsageFields:
    return {
        "input_tokens": counts.get("input_tokens"),
        "output_tokens": counts.get("output_tokens"),
        "total_tokens": counts.get("total_tokens"),
        "cached_input_tokens": counts.get("cached_input_tokens"),
    }


def _counted(value: object) -> int | None:
    """The value if it is a token count, else ``None``.

    Every reported token value must be a nonnegative integer. ``type`` is
    compared exactly so ``True`` is not counted as ``1``.
    """
    if type(value) is int and value >= 0:
        return value
    return None


def _counted_from_mapping(mapping: Mapping[str, object]) -> _TokenCounts:
    return {
        name: count for name in _TOKEN_FIELDS if (count := _counted(mapping.get(name))) is not None
    }


def _counted_from_attrs(obj: object) -> _TokenCounts:
    return {
        name: count
        for name in _TOKEN_FIELDS
        if (count := _counted(getattr(obj, name))) is not None
    }


def _sum_tokens(left: _TokenCounts | None, right: _TokenCounts | None) -> _TokenCounts | None:
    if not right:
        return left or None
    if not left:
        return right
    return {
        name: left.get(name, 0) + right.get(name, 0)
        for name in _TOKEN_FIELDS
        if name in left or name in right
    }


def _parse_nonnegative_cost(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        amount = Decimal(value)
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return amount


def _normalize_currency(currency: str | None) -> str | None:
    if currency is None:
        return None
    stripped = currency.strip().upper()
    return stripped or None


class SessionUsageTotals(BaseModel):
    """Cumulative per-turn usage and cost recorded on a native session so far.

    Passed back to an adapter on resume so a provider whose native result frames
    report session-cumulative totals (such as Claude Code's ``modelUsage`` and
    ``total_cost_usd``) can subtract prior turns' spend and emit per-turn deltas.
    """

    model_config = FROZEN

    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)
    cost: str | None = None
    currency: str | None = None

    def with_usage(self, payload: UsageUpdatedPayload) -> SessionUsageTotals:
        """Return a copy whose token counts are superseded by ``payload``.

        Empty or all-invalid payloads are ignored so they cannot erase prior
        valid token counts.
        """
        counts = _counted_from_attrs(payload)
        if not counts:
            return self
        return self.model_copy(update=dict(_to_usage_fields(counts)))

    def with_cost(self, payload: CostUpdatedPayload) -> SessionUsageTotals:
        """Return a copy whose cost and currency are superseded by ``payload``.

        Invalid or negative costs are ignored so they cannot clobber a prior
        valid cost or leave an orphaned currency behind.
        """
        parsed = _parse_nonnegative_cost(payload.cost)
        if parsed is None:
            return self
        return self.model_copy(
            update={
                "cost": format(parsed, "f"),
                "currency": _normalize_currency(payload.currency),
            }
        )

    @classmethod
    def record(
        cls,
        current: SessionUsageTotals | None,
        payload: UsageUpdatedPayload | CostUpdatedPayload,
    ) -> SessionUsageTotals | None:
        """Fold a turn's latest usage or cost payload into ``current``.

        Returns ``current`` unchanged (including ``None``) when ``payload``
        carries no valid token count or cost, so empty/invalid payloads never
        clobber prior figures or materialize an empty model.
        """
        base = current if current is not None else cls()
        updated = (
            base.with_usage(payload)
            if isinstance(payload, UsageUpdatedPayload)
            else base.with_cost(payload)
        )
        return current if updated is base else updated

    def _token_counts(self) -> _TokenCounts:
        return _counted_from_attrs(self)


def add_session_usage(
    prior: SessionUsageTotals | None,
    delta: SessionUsageTotals | None,
) -> SessionUsageTotals | None:
    """Fold one turn's reported usage and cost into a session's cumulative totals."""
    if delta is None:
        return prior
    if prior is None:
        prior = SessionUsageTotals()

    prior_cost = _parse_nonnegative_cost(prior.cost)
    delta_cost = _parse_nonnegative_cost(delta.cost)
    prior_currency = _normalize_currency(prior.currency) if prior_cost is not None else None
    delta_currency = _normalize_currency(delta.currency) if delta_cost is not None else None

    cost: str | None = format(prior_cost, "f") if prior_cost is not None else None
    currency: str | None = prior_currency
    if delta_cost is not None:
        if prior_cost is None:
            cost = format(delta_cost, "f")
            currency = delta_currency
        elif prior_currency == delta_currency:
            cost = format(prior_cost + delta_cost, "f")

    summed = _sum_tokens(prior._token_counts(), delta._token_counts())
    if summed is None and cost is None:
        return None
    tokens: UsageFields = _to_usage_fields(summed) if summed is not None else {}
    return SessionUsageTotals(
        **tokens,
        cost=cost,
        currency=currency,
    )


def _delta_and_next(
    cumulative: UsageFields,
    baseline: _TokenCounts | None,
) -> tuple[UsageFields, _TokenCounts | None]:
    """Per-turn delta and next baseline for a session-cumulative frame.

    Invalid or negative counts are filtered first so they cannot trigger a
    spurious counter reset or leak into the delta. A real counter reset
    (any valid count below its prior baseline) emits the normalized frame and
    resets the baseline to it; a monotonic advance preserves any prior category
    baseline omitted by the frame.
    """
    normalized = _counted_from_mapping(cumulative)
    if not normalized:
        return {}, baseline
    if baseline is None or any(
        name in baseline and normalized[name] < baseline[name] for name in normalized
    ):
        return _to_usage_fields(normalized), normalized
    delta: _TokenCounts = {
        name: total - baseline.get(name, 0) for name, total in normalized.items()
    }
    return _to_usage_fields(delta), {**baseline, **normalized}


class SessionUsageBaseline:
    """Track session-cumulative usage and cost so each turn emits its own delta.

    Providers whose native result frames report session-cumulative totals
    across turns and across resume (such as Claude Code's ``modelUsage`` and
    ``total_cost_usd``) seed this baseline on start/resume, read per-turn
    deltas against it, and fold fallback per-turn readings when a turn ends
    without a cumulative frame.
    """

    def __init__(self, *, currency: str = "USD") -> None:
        self._currency = currency.strip().upper()
        self._tokens: _TokenCounts | None = None
        self._cost: Decimal | None = None

    def seed(self, totals: SessionUsageTotals | None) -> None:
        """Seed the prior session cumulative totals when starting or resuming."""
        if totals is None:
            self._tokens = None
            self._cost = None
            return
        self._tokens = totals._token_counts() or None
        prior_currency = _normalize_currency(totals.currency)
        if prior_currency is None or prior_currency == self._currency:
            self._cost = _parse_nonnegative_cost(totals.cost)
        else:
            self._cost = None

    def delta(self, cumulative: UsageFields) -> UsageFields:
        """Per-turn delta against the current baseline without advancing it."""
        turn_delta, _ = _delta_and_next(cumulative, self._tokens)
        return turn_delta

    def commit_cumulative(self, cumulative: UsageFields) -> UsageFields:
        """Return per-turn delta from ``cumulative`` and advance the baseline."""
        turn_delta, self._tokens = _delta_and_next(cumulative, self._tokens)
        return turn_delta

    def commit_turn(self, turn_usage: UsageFields | None) -> None:
        """Fold a per-turn usage reading into the baseline."""
        if turn_usage is None:
            return
        self._tokens = _sum_tokens(self._tokens, _counted_from_mapping(turn_usage))

    def commit_cost(self, total_cost: float | None) -> Decimal | None:
        """Per-turn delta from a session-cumulative cost, advancing the baseline."""
        if (
            total_cost is None
            or isinstance(total_cost, bool)
            or not isfinite(total_cost)
            or total_cost < 0
        ):
            return None
        reported = Decimal(str(total_cost))
        prior = self._cost
        self._cost = reported
        if prior is None or reported < prior:
            return reported
        return reported - prior


def input_with_cache_reads(input_tokens: object, cache_read_tokens: object) -> int | None:
    """The canonical input of a provider that reports its cache reads apart.

    Some providers' input (Anthropic's, and OpenCode's and Prime Agent's
    figures) leaves out the input served from cache and reports it on its own.
    The canonical ``input_tokens`` counts all of the input, cached part
    included, so an adapter adds the cache reads back with this, from the raw
    provider figures only, never to an already canonical value. Cache creation
    is not added. Input the provider did not report stays unreported rather
    than being made up from the cache reads alone; without a cache-read
    figure the reported input stands.
    """
    reported = _counted(input_tokens)
    if reported is None:
        return None
    cache_reads = _counted(cache_read_tokens)
    return reported if cache_reads is None else reported + cache_reads


def _counted_fields(
    input_tokens: object,
    output_tokens: object,
    total_tokens: object,
    cached_input_tokens: object,
) -> _TokenCounts:
    """The canonical fields that carry a token count, by payload field name."""
    return _counted_from_mapping(
        {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "cached_input_tokens": cached_input_tokens,
        }
    )


class TurnUsage:
    """Accumulate a provider's usage frames into one turn's totals.

    ``add`` takes what a single request spent and sums it; ``replace`` takes
    figures that are already the turn's own and supersedes the running total
    with them. A field is reported only when every frame that contributed
    supplied it, so a partial sum is left absent rather than understating the
    turn. Nothing here derives a category from another: a total the provider
    never sent stays absent.

    The figures passed in must already be canonical, ``input_tokens`` with the
    cached input inside it (see ``UsageUpdatedPayload``); folding a provider's
    separate cache-read count into its input is the adapter's wire mapping.
    """

    def __init__(self) -> None:
        self._totals: _TokenCounts = {}
        self._counts: dict[_TokenField, int] = {}
        self._frames = 0
        self._frame_ids: set[str] = set()
        self._final = False

    def reset(self) -> None:
        """Forget the previous turn. Call from the adapter's ``begin_turn``."""
        self._totals = {}
        self._counts = {}
        self._frames = 0
        self._frame_ids = set()
        self._final = False

    @property
    def reported(self) -> bool:
        """Whether any frame has contributed a token count to this turn."""
        return bool(self._totals)

    def add(
        self,
        turn_id: UUID | None,
        *,
        frame_id: str | None = None,
        input_tokens: object = None,
        output_tokens: object = None,
        total_tokens: object = None,
        cached_input_tokens: object = None,
    ) -> list[UsageUpdatedPayload]:
        """Add one request's usage and report the turn's totals so far.

        ``frame_id`` identifies the provider frame the figures came from. A
        frame may be re-delivered — a replayed stream, a retried read, a
        reconnect that repeats history — and the same request must not be
        counted twice.
        """
        if self._final:
            # The turn already reported its own authoritative figures. A frame
            # trailing them would restart the running total and report a
            # smaller one, which is the opposite of superseding it.
            return []
        if frame_id:
            if frame_id in self._frame_ids:
                return []
            self._frame_ids.add(frame_id)
        counted = _counted_fields(input_tokens, output_tokens, total_tokens, cached_input_tokens)
        if not counted:
            return []
        self._frames += 1
        for name, value in counted.items():
            self._totals[name] = self._totals.get(name, 0) + value
            self._counts[name] = self._counts.get(name, 0) + 1
        return self._payloads(turn_id)

    def replace(
        self,
        turn_id: UUID | None,
        *,
        final: bool = True,
        input_tokens: object = None,
        output_tokens: object = None,
        total_tokens: object = None,
        cached_input_tokens: object = None,
    ) -> list[UsageUpdatedPayload]:
        """Report figures that are already the turn's totals.

        These supersede whatever the turn reported before. ``final`` closes the
        turn to further frames, which is what a provider's terminal usage
        means; a provider that keeps sending its own running totals passes
        ``final=False``. A running total arriving after the terminal one is
        ignored like any other trailing frame.
        """
        if self._final and not final:
            return []
        counted = _counted_fields(input_tokens, output_tokens, total_tokens, cached_input_tokens)
        if not counted:
            return []
        self._totals = counted
        self._counts = dict.fromkeys(counted, 1)
        self._frames = 1
        self._final = final
        return self._payloads(turn_id)

    def report(self, turn_id: UUID | None) -> list[UsageUpdatedPayload]:
        """The turn's totals so far, for a provider that reports only at the end.

        Frames are still added as they arrive so the figures are ready, but
        nothing is published until the adapter asks.
        """
        return self._payloads(turn_id)

    def fields(self) -> UsageFields | None:
        """The turn's currently reportable token totals as canonical ``UsageFields``."""
        reported: _TokenCounts = {
            name: value
            for name, value in self._totals.items()
            if self._counts.get(name) == self._frames
        }
        if not reported:
            return None
        return _to_usage_fields(reported)

    def _payloads(self, turn_id: UUID | None) -> list[UsageUpdatedPayload]:
        current = self.fields()
        if current is None:
            return []
        return [UsageUpdatedPayload(turn_id=turn_id, **current)]
