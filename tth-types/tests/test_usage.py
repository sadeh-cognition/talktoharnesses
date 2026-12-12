"""The turn-usage accumulator every adapter reports through."""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from tth_types.events import CostUpdatedPayload, UsageUpdatedPayload
from tth_types.usage import (
    SessionUsageBaseline,
    SessionUsageTotals,
    TurnUsage,
    add_session_usage,
    input_with_cache_reads,
)


def test_each_report_is_the_turn_total_so_far_not_the_increment() -> None:
    """The canonical payload's whole contract, in one place instead of six."""
    usage = TurnUsage()
    turn = uuid4()

    first = usage.add(turn, input_tokens=10, output_tokens=3)
    assert [(p.input_tokens, p.output_tokens) for p in first] == [(10, 3)]

    second = usage.add(turn, input_tokens=20, output_tokens=5)
    assert [(p.input_tokens, p.output_tokens) for p in second] == [(30, 8)]


def test_a_redelivered_frame_is_not_counted_twice() -> None:
    """A replayed stream or a retried read repeats frames the turn already had."""
    usage = TurnUsage()
    turn = uuid4()

    assert usage.add(turn, frame_id="m1", input_tokens=10)
    assert usage.add(turn, frame_id="m1", input_tokens=10) == []
    assert [p.input_tokens for p in usage.report(turn)] == [10]


def test_terminal_figures_supersede_the_running_total_and_close_the_turn() -> None:
    """A frame trailing the terminal one must not report a smaller total."""
    usage = TurnUsage()
    turn = uuid4()

    usage.add(turn, input_tokens=10, output_tokens=3)
    usage.add(turn, input_tokens=20, output_tokens=5)
    final = usage.replace(turn, input_tokens=31, output_tokens=9, total_tokens=40)
    assert [(p.input_tokens, p.output_tokens, p.total_tokens) for p in final] == [(31, 9, 40)]

    assert usage.add(turn, input_tokens=7, output_tokens=1) == []
    assert [p.input_tokens for p in usage.report(turn)] == [31]


def test_a_running_total_trailing_the_terminal_one_is_ignored() -> None:
    """A protocol-level running total must not reopen a turn a provider closed."""
    usage = TurnUsage()
    turn = uuid4()

    usage.replace(turn, input_tokens=31, output_tokens=9)
    assert usage.replace(turn, final=False, input_tokens=5, output_tokens=1) == []
    assert [p.input_tokens for p in usage.report(turn)] == [31]


def test_a_provider_reporting_its_own_running_totals_is_not_closed() -> None:
    """Some providers count cumulatively themselves; each reading supersedes."""
    usage = TurnUsage()
    turn = uuid4()

    usage.replace(turn, final=False, input_tokens=10, output_tokens=3)
    later = usage.replace(turn, final=False, input_tokens=30, output_tokens=8)
    assert [(p.input_tokens, p.output_tokens) for p in later] == [(30, 8)]


def test_a_category_only_some_frames_report_is_left_absent() -> None:
    """Summing the frames that did report would understate the turn."""
    usage = TurnUsage()
    turn = uuid4()

    usage.add(turn, input_tokens=10, output_tokens=3, total_tokens=13)
    payloads = usage.add(turn, input_tokens=20, output_tokens=5)
    assert [(p.input_tokens, p.total_tokens) for p in payloads] == [(30, None)]


def test_only_nonnegative_integers_count() -> None:
    """Booleans, floats, strings and negatives are not token counts."""
    usage = TurnUsage()
    turn = uuid4()

    assert usage.add(turn, input_tokens=True, output_tokens="7", total_tokens=-1) == []
    assert usage.add(turn, input_tokens=1.5, cached_input_tokens=None) == []
    assert usage.reported is False


def test_a_new_turn_starts_from_nothing() -> None:
    usage = TurnUsage()
    first, second = uuid4(), uuid4()

    usage.add(first, input_tokens=10)
    usage.replace(first, input_tokens=12)
    usage.reset()

    assert [p.input_tokens for p in usage.add(second, input_tokens=7)] == [7]


def test_cache_reads_reported_apart_are_added_back_to_reported_input() -> None:
    assert input_with_cache_reads(3, 9) == 12
    assert input_with_cache_reads(3, None) == 3
    # Input is never made up from the cache reads alone.
    assert input_with_cache_reads(None, 9) is None
    assert input_with_cache_reads(True, 9) is None
    assert input_with_cache_reads(3, -1) == 3


def test_add_session_usage_sums_tokens_and_exact_decimal_cost() -> None:
    turn1 = SessionUsageTotals(
        input_tokens=25_533,
        output_tokens=342,
        cached_input_tokens=8_360,
        cost="0.0846",
        currency="USD",
    )
    turn2 = SessionUsageTotals(
        input_tokens=24_826,
        output_tokens=9,
        cached_input_tokens=24_822,
        cost="0.0195",
        currency="USD",
    )
    after1 = add_session_usage(None, turn1)
    assert after1 == turn1
    after2 = add_session_usage(after1, turn2)
    assert after2 == SessionUsageTotals(
        input_tokens=50_359,
        output_tokens=351,
        cached_input_tokens=33_182,
        cost="0.1041",
        currency="USD",
    )
    # A turn without cost still adds its tokens without dropping prior cost.
    turn3 = SessionUsageTotals(input_tokens=100, output_tokens=10)
    after3 = add_session_usage(after2, turn3)
    assert after3 == SessionUsageTotals(
        input_tokens=50_459,
        output_tokens=361,
        cached_input_tokens=33_182,
        cost="0.1041",
        currency="USD",
    )


def test_session_usage_totals_rejects_negative_tokens_and_cleans_invalid_cost() -> None:
    with pytest.raises(ValidationError):
        SessionUsageTotals.model_validate({"input_tokens": -1})

    # with_usage ignores negative token counts on raw payloads rather than raising,
    # and empty or all-invalid payloads do not erase previously recorded counts.
    updated = SessionUsageTotals().with_usage(
        UsageUpdatedPayload(input_tokens=-5, output_tokens=7, cached_input_tokens=0)
    )
    assert updated == SessionUsageTotals(output_tokens=7, cached_input_tokens=0)
    assert updated.with_usage(UsageUpdatedPayload()) is updated
    assert updated.with_usage(UsageUpdatedPayload(input_tokens=-1)) is updated
    updated = updated.with_cost(CostUpdatedPayload(cost="0.01", currency=" usd "))
    assert (updated.cost, updated.currency) == ("0.01", "USD")
    # Invalid or negative costs do not overwrite a prior valid cost or orphan currency.
    assert updated.with_cost(CostUpdatedPayload(cost="-0.5", currency="EUR")) == updated
    assert updated.with_cost(CostUpdatedPayload(cost="not-a-number", currency="EUR")) == updated
    assert (
        SessionUsageTotals().with_cost(CostUpdatedPayload(cost="not-a-number", currency="USD"))
        == SessionUsageTotals()
    )

    # record preserves None on empty/invalid payloads rather than materializing an empty model.
    assert SessionUsageTotals.record(None, UsageUpdatedPayload()) is None
    assert SessionUsageTotals.record(None, UsageUpdatedPayload(input_tokens=-3)) is None
    assert SessionUsageTotals.record(None, CostUpdatedPayload(cost="-1", currency="USD")) is None
    recorded = SessionUsageTotals.record(
        None, UsageUpdatedPayload(input_tokens=12, output_tokens=3)
    )
    assert recorded == SessionUsageTotals(input_tokens=12, output_tokens=3)
    assert SessionUsageTotals.record(recorded, UsageUpdatedPayload()) is recorded
    recorded = SessionUsageTotals.record(recorded, CostUpdatedPayload(cost="0.02", currency="usd"))
    assert recorded == SessionUsageTotals(
        input_tokens=12, output_tokens=3, cost="0.02", currency="USD"
    )
    assert (
        SessionUsageTotals.record(recorded, CostUpdatedPayload(cost="bad", currency="EUR"))
        is recorded
    )

    # Invalid prior cost is dropped and never leaves an orphaned currency behind.
    bad_prior = SessionUsageTotals(input_tokens=10, cost="-0.5", currency="USD")
    merged = add_session_usage(bad_prior, SessionUsageTotals(input_tokens=5))
    assert merged == SessionUsageTotals(input_tokens=15, cost=None, currency=None)

    # All-empty or invalid-only totals collapse to None.
    assert (
        add_session_usage(
            SessionUsageTotals(cost="not-a-number", currency="USD"), SessionUsageTotals()
        )
        is None
    )


def test_session_usage_baseline_tracks_deltas_fallbacks_and_resets() -> None:
    baseline = SessionUsageBaseline(currency="USD")
    baseline.seed(
        SessionUsageTotals(
            input_tokens=100,
            output_tokens=10,
            cached_input_tokens=80,
            cost="0.05",
            currency="usd",
        )
    )

    # delta previews without advancing the baseline.
    assert baseline.delta(
        {"input_tokens": 130, "output_tokens": 15, "cached_input_tokens": 100}
    ) == {
        "input_tokens": 30,
        "output_tokens": 5,
        "total_tokens": None,
        "cached_input_tokens": 20,
    }
    assert baseline.commit_cumulative(
        {"input_tokens": 160, "output_tokens": 18, "cached_input_tokens": 120}
    ) == {
        "input_tokens": 60,
        "output_tokens": 8,
        "total_tokens": None,
        "cached_input_tokens": 40,
    }
    assert baseline.commit_cost(0.08) == Decimal("0.03")

    # Per-turn fallback folds onto the committed baseline (e.g. from TurnUsage.fields()).
    turn = TurnUsage()
    turn.add(uuid4(), input_tokens=40, output_tokens=2)
    baseline.commit_turn(turn.fields())
    assert baseline.delta(
        {"input_tokens": 250, "output_tokens": 25, "cached_input_tokens": 150}
    ) == {
        "input_tokens": 50,
        "output_tokens": 5,
        "total_tokens": None,
        "cached_input_tokens": 30,
    }

    # Invalid/negative token counts are filtered before delta computation and never
    # trigger a spurious counter reset or wipe the baseline.
    assert baseline.commit_cumulative({"input_tokens": 220, "output_tokens": -5}) == {
        "input_tokens": 20,
        "output_tokens": None,
        "total_tokens": None,
        "cached_input_tokens": None,
    }
    assert baseline.commit_cumulative({"input_tokens": -1}) == {}
    # Categories omitted by a monotonic frame keep their prior baseline (output=20, cached=120).
    assert baseline.delta(
        {"input_tokens": 240, "output_tokens": 25, "cached_input_tokens": 150}
    ) == {
        "input_tokens": 20,
        "output_tokens": 5,
        "total_tokens": None,
        "cached_input_tokens": 30,
    }

    # Counter reset below baseline emits normalized figures rather than negatives.
    assert baseline.commit_cumulative({"input_tokens": 10, "output_tokens": 1}) == {
        "input_tokens": 10,
        "output_tokens": 1,
        "total_tokens": None,
        "cached_input_tokens": None,
    }
    assert baseline.commit_cost(0.01) == Decimal("0.01")

    # Non-matching seeded currency does not distort USD cost deltas, and bools are rejected.
    baseline.seed(SessionUsageTotals(cost="5.00", currency="EUR"))
    assert baseline.commit_cost(0.02) == Decimal("0.02")
    assert baseline.commit_cost(True) is None
