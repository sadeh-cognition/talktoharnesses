"""Claude session-cumulative usage and cost delta tests across turns and resume."""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
from tth_types.adapter import ResumeSessionRequest, TurnRequest
from tth_types.events import CostUpdatedPayload, UsageUpdatedPayload
from tth_types.usage import SessionUsageTotals, add_session_usage

from tests.claude_transport import ScriptedClaudeClient, fake_client_adapter
from tests.harness.helpers import harness_config, turn_events
from tests.releases import compatible_probe, launch_snapshot
from tth_claude.harness.normalizer import ClaudeNormalizer
from tth_claude.harness.schemas import (
    ClaudeAssistantMessage,
    ClaudeResultMessage,
    ClaudeTextBlock,
)


def test_a_steered_turn_with_cumulative_model_usage_reports_turn_delta() -> None:
    """``modelUsage`` is session-cumulative, so a steered turn never sums two cumulative results."""
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")
    normalizer.seed_session_usage(
        SessionUsageTotals(
            input_tokens=100,
            output_tokens=10,
            cached_input_tokens=80,
            cost="0.05",
            currency="USD",
        )
    )
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)

    def result(
        input_tokens: int,
        cache_reads: int,
        output_tokens: int,
        cost: float,
    ) -> ClaudeResultMessage:
        return ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            total_cost_usd=cost,
            model_usage={
                "claude-a": {
                    "inputTokens": input_tokens,
                    "outputTokens": output_tokens,
                    "cacheReadInputTokens": cache_reads,
                }
            },
        )

    # Query 1 raises cumulative session from (100, 10, 80, $0.05) to (125, 11, 100, $0.06).
    held = next(
        e
        for e in normalizer.continue_after(result(25, 100, 11, 0.06))
        if isinstance(e, UsageUpdatedPayload)
    )
    assert (held.input_tokens, held.output_tokens, held.cached_input_tokens) == (25, 1, 20)

    # Query 2 reaches (161, 12, 130, $0.075); turn delta is (61, 2, 50, $0.025).
    terminal = normalizer.finish_turn(result(31, 130, 12, 0.075), interrupted=False)
    final = next(e for e in terminal if isinstance(e, UsageUpdatedPayload))
    cost = next(e for e in terminal if isinstance(e, CostUpdatedPayload))
    assert (final.input_tokens, final.output_tokens, final.cached_input_tokens) == (61, 2, 50)
    assert (cost.cost, cost.currency) == ("0.025", "USD")


def test_multi_turn_session_emits_per_turn_deltas_for_model_usage_and_cost() -> None:
    """Repeated turns in one Claude session subtract prior cumulative totals (SBA-11)."""
    # Cumulative figures from SBA-11 (Run #229 local-000 turns 1-5):
    # (uncached_input, cache_read, output, total_cost_usd)
    cumulative_turns = [
        (17_173, 8_360, 342, 0.0846),
        (17_177, 33_182, 351, 0.1041),
        (17_181, 62_226, 360, 0.1147),
        (17_185, 93_180, 369, 0.1245),
        (17_189, 125_769, 496, 0.1363),
    ]
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")

    deltas: list[tuple[int, int, int, Decimal]] = []
    for uncached, cached, output, cost in cumulative_turns:
        turn_id = uuid4()
        normalizer.begin_turn(turn_id)
        events = normalizer.finish_turn(
            ClaudeResultMessage(
                subtype="success",
                session_id="sess-1",
                total_cost_usd=cost,
                model_usage={
                    "claude-sonnet": {
                        "inputTokens": uncached,
                        "cacheReadInputTokens": cached,
                        "outputTokens": output,
                    }
                },
            ),
            interrupted=False,
        )
        u = next(e for e in events if isinstance(e, UsageUpdatedPayload))
        c = next(e for e in events if isinstance(e, CostUpdatedPayload))
        assert u.input_tokens is not None
        assert u.cached_input_tokens is not None
        assert u.output_tokens is not None
        deltas.append((u.input_tokens, u.cached_input_tokens, u.output_tokens, Decimal(c.cost)))

    assert deltas == [
        (25_533, 8_360, 342, Decimal("0.0846")),
        (24_826, 24_822, 9, Decimal("0.0195")),
        (29_048, 29_044, 9, Decimal("0.0106")),
        (30_958, 30_954, 9, Decimal("0.0098")),
        (32_593, 32_589, 127, Decimal("0.0118")),
    ]
    assert sum(d[0] for d in deltas) == 142_958
    assert sum(d[1] for d in deltas) == 125_769
    assert sum(d[2] for d in deltas) == 496
    assert sum((d[3] for d in deltas), Decimal(0)) == Decimal("0.1363")


def test_resumed_normalizer_seeded_with_prior_usage_emits_exact_per_turn_deltas() -> None:
    """Resuming in a fresh adapter process (``--resume``) produces identical per-turn deltas."""
    cumulative_turns = [
        (17_173, 8_360, 342, 0.0846),
        (17_177, 33_182, 351, 0.1041),
        (17_181, 62_226, 360, 0.1147),
    ]
    prior: SessionUsageTotals | None = None
    deltas: list[tuple[int, int, int, Decimal]] = []

    for uncached, cached, output, cost in cumulative_turns:
        normalizer = ClaudeNormalizer()
        normalizer.set_session("sess-1")
        normalizer.seed_session_usage(prior)
        normalizer.begin_turn(uuid4())
        # Live per-request assistant usage during the turn is already per-turn.
        if prior is not None:
            turn_uncached = uncached - (
                (prior.input_tokens or 0) - (prior.cached_input_tokens or 0)
            )
            turn_cached = cached - (prior.cached_input_tokens or 0)
            turn_out = output - (prior.output_tokens or 0)
            live = normalizer.on_message(
                ClaudeAssistantMessage(
                    content=[ClaudeTextBlock(text="step")],
                    model="claude-sonnet",
                    session_id="sess-1",
                    message_id=f"m-{output}",
                    usage={
                        "input_tokens": turn_uncached,
                        "cache_read_input_tokens": turn_cached,
                        "output_tokens": turn_out,
                    },
                )
            )
            live_usage = next(e for e in live if isinstance(e, UsageUpdatedPayload))
            assert (
                live_usage.input_tokens,
                live_usage.cached_input_tokens,
                live_usage.output_tokens,
            ) == (turn_uncached + turn_cached, turn_cached, turn_out)

        events = normalizer.finish_turn(
            ClaudeResultMessage(
                subtype="success",
                session_id="sess-1",
                total_cost_usd=cost,
                model_usage={
                    "claude-sonnet": {
                        "inputTokens": uncached,
                        "cacheReadInputTokens": cached,
                        "outputTokens": output,
                    }
                },
            ),
            interrupted=False,
        )
        u = next(e for e in events if isinstance(e, UsageUpdatedPayload))
        c = next(e for e in events if isinstance(e, CostUpdatedPayload))
        assert u.input_tokens is not None
        assert u.cached_input_tokens is not None
        assert u.output_tokens is not None
        deltas.append((u.input_tokens, u.cached_input_tokens, u.output_tokens, Decimal(c.cost)))
        prior = add_session_usage(
            prior,
            SessionUsageTotals().with_usage(u).with_cost(c),
        )

    assert deltas == [
        (25_533, 8_360, 342, Decimal("0.0846")),
        (24_826, 24_822, 9, Decimal("0.0195")),
        (29_048, 29_044, 9, Decimal("0.0106")),
    ]


def test_counter_reset_below_seeded_baseline_never_emits_negative_usage_or_cost() -> None:
    """If the CLI restarts its counters from zero on resume, emit the reported figures."""
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")
    normalizer.seed_session_usage(
        SessionUsageTotals(
            input_tokens=50_000,
            cached_input_tokens=40_000,
            output_tokens=1_000,
            cost="0.25",
            currency="USD",
        )
    )
    normalizer.begin_turn(uuid4())
    events = normalizer.finish_turn(
        ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            total_cost_usd=0.02,
            model_usage={
                "claude-sonnet": {
                    "inputTokens": 100,
                    "cacheReadInputTokens": 4_900,
                    "outputTokens": 50,
                }
            },
        ),
        interrupted=False,
    )
    u = next(e for e in events if isinstance(e, UsageUpdatedPayload))
    c = next(e for e in events if isinstance(e, CostUpdatedPayload))
    assert (u.input_tokens, u.cached_input_tokens, u.output_tokens) == (5_000, 4_900, 50)
    assert (c.cost, c.currency) == ("0.02", "USD")


def test_steered_turn_final_result_without_usage_preserves_query2_live_usage_and_baseline() -> None:
    """A steered turn whose final result omits usage keeps Query 2's live tokens and folds them."""
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")
    normalizer.seed_session_usage(
        SessionUsageTotals(input_tokens=100, output_tokens=10, cached_input_tokens=80)
    )
    normalizer.begin_turn(uuid4())

    # Query 1 ends with cumulative modelUsage -> delta (25, 1, 20).
    held = next(
        e
        for e in normalizer.continue_after(
            ClaudeResultMessage(
                subtype="success",
                session_id="sess-1",
                model_usage={
                    "claude-a": {
                        "inputTokens": 25,
                        "outputTokens": 11,
                        "cacheReadInputTokens": 100,
                    }
                },
            )
        )
        if isinstance(e, UsageUpdatedPayload)
    )
    assert (held.input_tokens, held.output_tokens, held.cached_input_tokens) == (25, 1, 20)

    # Query 2 streams an assistant message adding (30, 4, 25) -> live total (55, 5, 45).
    live = next(
        e
        for e in normalizer.on_message(
            ClaudeAssistantMessage(
                content=[ClaudeTextBlock(text="continued")],
                model="claude-a",
                session_id="sess-1",
                message_id="m-steer-2",
                usage={
                    "input_tokens": 5,
                    "output_tokens": 4,
                    "cache_read_input_tokens": 25,
                },
            )
        )
        if isinstance(e, UsageUpdatedPayload)
    )
    assert (live.input_tokens, live.output_tokens, live.cached_input_tokens) == (55, 5, 45)

    # Final result carries no usage: must not regress back to (25, 1, 20) and must fold (55, 5, 45).
    terminal = normalizer.finish_turn(
        ClaudeResultMessage(subtype="success", session_id="sess-1"),
        interrupted=False,
    )
    assert not any(isinstance(e, UsageUpdatedPayload) for e in terminal)

    # Next turn's cumulative baseline is now (155, 15, 125).
    normalizer.begin_turn(uuid4())
    next_events = normalizer.finish_turn(
        ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            model_usage={
                "claude-a": {
                    "inputTokens": 35,
                    "outputTokens": 20,
                    "cacheReadInputTokens": 140,
                }
            },
        ),
        interrupted=False,
    )
    next_usage = next(e for e in next_events if isinstance(e, UsageUpdatedPayload))
    assert (next_usage.input_tokens, next_usage.output_tokens, next_usage.cached_input_tokens) == (
        20,
        5,
        15,
    )


@pytest.mark.asyncio
async def test_resumed_claude_adapter_emits_per_turn_usage_and_cost_deltas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resuming in a new adapter passes prior session totals so Turn 2 emits only its delta."""
    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", compatible_probe)
    clients: list[ScriptedClaudeClient] = []

    def factory(options: object) -> ScriptedClaudeClient:
        client = ScriptedClaudeClient(options=options)
        clients.append(client)
        return client

    adapter = fake_client_adapter(factory)
    await adapter.probe(harness_config())
    session = await adapter.resume(
        ResumeSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=harness_config(),
            native_session_id="sess-resumed",
            launch=launch_snapshot(),
            session_usage=SessionUsageTotals(
                input_tokens=25_533,
                cached_input_tokens=8_360,
                output_tokens=342,
                cost="0.0846",
                currency="USD",
            ),
        )
    )
    client = clients[0]
    turn2_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn2_id, prompt="turn 2"))
    client.started("turn 2")
    client.say("m2", "reply 2")
    client.result(
        cost=0.1041,
        model_usage={
            "claude-sonnet": {
                "inputTokens": 17_177,
                "cacheReadInputTokens": 33_182,
                "outputTokens": 351,
            }
        },
    )
    client.completed("turn 2")
    events = await turn_events(adapter, session)
    usage = [e for e in events if isinstance(e, UsageUpdatedPayload)][-1]
    cost = [e for e in events if isinstance(e, CostUpdatedPayload)][-1]
    assert (usage.input_tokens, usage.cached_input_tokens, usage.output_tokens) == (
        24_826,
        24_822,
        9,
    )
    assert (cost.cost, cost.currency) == ("0.0195", "USD")
    await adapter.close(session)
