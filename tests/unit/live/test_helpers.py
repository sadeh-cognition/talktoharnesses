"""Fail-closed behavior for shared live-gate event collection."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from tests.live.gate import advertised_features
from tests.live.helpers import InteractionResolver, LiveStream, StreamTimeout, rule_matcher
from tests.live.report import GateFailures, GateReport, MissingUsage, format_reports

from talktoharnesses.domain.enums import (
    ApprovalDecision,
    ApprovalRuleDecision,
    FileOperation,
    HarnessKind,
    InteractionKind,
)
from talktoharnesses.domain.events import (
    ConversationEvent,
    InteractionRequestedPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnQueuedPayload,
    TurnStartedPayload,
    UsageUpdatedPayload,
)
from talktoharnesses.domain.models import (
    ApprovalRequestPayload,
    CommandApprovalAction,
    ConversationRuleScope,
    ExactArgvMatcher,
    ExactPathMatcher,
    FileApprovalAction,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModeInfo,
)


def _event(conversation_id: UUID, sequence: int, payload: Any) -> ConversationEvent:
    return ConversationEvent(
        conversation_id=conversation_id,
        sequence=sequence,
        timestamp=datetime.now(UTC),
        type=payload.type,
        payload=payload,
    )


def _stream(items: list[ConversationEvent]) -> AsyncIterator[ConversationEvent]:
    async def _events() -> AsyncIterator[ConversationEvent]:
        for item in items:
            yield item

    return _events()


def _live(
    items: AsyncIterator[ConversationEvent],
    on_event: Callable[[ConversationEvent], Awaitable[None]],
    report: GateReport | None = None,
) -> LiveStream:
    """A stream over ``items``; a reopen reads on from where they stopped."""
    return LiveStream(lambda _sequence: items, on_event, report)


@pytest.mark.asyncio
async def test_collect_turn_answers_interaction_before_waiting_for_terminal() -> None:
    conversation_id = uuid4()
    turn_id = uuid4()
    interaction_id = uuid4()
    resolved: list[UUID] = []
    decisions: list[ApprovalDecision] = []

    async def on_event(event: ConversationEvent) -> None:
        payload = event.payload
        if isinstance(payload, InteractionRequestedPayload):
            resolved.append(payload.interaction_id)
            decisions.append(ApprovalDecision.ALLOW_ONCE)

    stream = _live(
        _stream(
            [
                _event(
                    conversation_id,
                    1,
                    InteractionRequestedPayload(
                        turn_id=turn_id,
                        interaction_id=interaction_id,
                        kind=InteractionKind.APPROVAL,
                        request=ApprovalRequestPayload(),
                    ),
                ),
                _event(
                    conversation_id,
                    2,
                    TurnCompletedPayload(turn_id=turn_id, terminal_reason="end_turn"),
                ),
            ]
        ),
        on_event,
    )
    events = await stream.collect_turn(turn_id, timeout=1.0)
    assert [event.type for event in events] == ["interaction_requested", "turn_completed"]
    assert resolved == [interaction_id]
    assert decisions == [ApprovalDecision.ALLOW_ONCE]


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["failed", "completed_without_interaction"])
async def test_collect_turn_rejects_invalid_live_evidence(terminal: str) -> None:
    conversation_id = uuid4()
    turn_id = uuid4()
    if terminal == "failed":
        payload: Any = TurnFailedPayload(
            turn_id=turn_id,
            error_code="provider_error",
            message="failed",
        )
    else:
        payload = TurnCompletedPayload(turn_id=turn_id, terminal_reason="end_turn")

    async def on_event(_event: ConversationEvent) -> None:
        return None

    stream = _live(_stream([_event(conversation_id, 1, payload)]), on_event)
    with pytest.raises(AssertionError):
        await stream.collect_turn(turn_id, timeout=1.0, min_interactions=1)


@pytest.mark.asyncio
async def test_collect_busy_turn_waits_for_target_turn_to_start() -> None:
    conversation_id = uuid4()
    turn_id = uuid4()
    command_id = uuid4()
    seen: list[str] = []
    progress_after: list[str] = []

    async def on_event(event: ConversationEvent) -> None:
        seen.append(event.type)

    async def on_progress() -> None:
        progress_after.append(seen[-1])

    stream = _live(
        _stream(
            [
                _event(
                    conversation_id,
                    1,
                    TurnQueuedPayload(
                        turn_id=turn_id,
                        command_id=command_id,
                        prompt="wait",
                    ),
                ),
                _event(
                    conversation_id,
                    2,
                    TurnStartedPayload(turn_id=turn_id, command_id=command_id),
                ),
                _event(
                    conversation_id,
                    3,
                    TurnCompletedPayload(turn_id=turn_id, terminal_reason="end_turn"),
                ),
            ]
        ),
        on_event,
    )

    await stream.collect_busy_turn(
        turn_id,
        on_progress=on_progress,
        expected_terminal="turn_completed",
        timeout=1.0,
    )

    assert progress_after == ["turn_started"]


@pytest.mark.asyncio
async def test_wait_until_keeps_the_events_it_read_when_it_times_out() -> None:
    conversation_id = uuid4()
    started = _event(conversation_id, 1, TurnStartedPayload(turn_id=uuid4()))

    async def _hangs() -> AsyncIterator[ConversationEvent]:
        yield started
        await asyncio.Event().wait()

    async def on_event(_event: ConversationEvent) -> None:
        return None

    stream = _live(_hangs(), on_event)
    with pytest.raises(StreamTimeout, match=r"within 0.05s; read \['turn_started'\]") as raised:
        await stream.wait_until(lambda _event: False, timeout=0.05)
    assert raised.value.events == [started]


@pytest.mark.asyncio
async def test_a_read_that_timed_out_reopens_the_stream_after_its_last_event() -> None:
    conversation_id, turn_id = uuid4(), uuid4()
    opened: list[int] = []

    def open_items(sequence: int) -> AsyncIterator[ConversationEvent]:
        opened.append(sequence)

        async def _events() -> AsyncIterator[ConversationEvent]:
            if sequence == 0:
                yield _event(conversation_id, 1, TurnStartedPayload(turn_id=turn_id))
                await asyncio.Event().wait()
            yield _event(conversation_id, 2, TurnCompletedPayload(turn_id=turn_id))

        return _events()

    handled: list[int] = []

    async def on_event(event: ConversationEvent) -> None:
        handled.append(event.sequence)

    stream = LiveStream(open_items, on_event)
    with pytest.raises(StreamTimeout):
        await stream.wait_until(lambda _event: False, timeout=0.05)
    window = await stream.wait_until(lambda event: event.type == "turn_completed")
    assert [event.sequence for event in window] == [2]
    assert opened == [0, 1] and handled == [1, 2]
    # After a skip the next read starts past the skipped events.
    await stream.skip_to(5)
    await stream.wait_until(lambda event: event.type == "turn_completed")
    assert opened == [0, 1, 5]
    await stream.aclose()


@pytest.mark.asyncio
async def test_collect_turn_requires_meaningful_usage_before_terminal() -> None:
    conversation_id = uuid4()
    turn_id = uuid4()

    async def on_event(_event: ConversationEvent) -> None:
        return None

    stream = _live(
        _stream(
            [
                _event(
                    conversation_id,
                    1,
                    UsageUpdatedPayload(turn_id=turn_id, input_tokens=10, output_tokens=2),
                ),
                _event(
                    conversation_id,
                    2,
                    TurnCompletedPayload(turn_id=turn_id, terminal_reason="end_turn"),
                ),
            ]
        ),
        on_event,
    )

    events = await stream.collect_turn(turn_id, timeout=1.0, require_usage=True)
    assert [event.type for event in events] == ["usage_updated", "turn_completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "zero",
        "negative",
        "wrong_turn",
    ],
)
async def test_collect_turn_rejects_invalid_usage(case: str) -> None:
    conversation_id = uuid4()
    turn_id = uuid4()
    payloads: list[Any] = []
    if case == "zero":
        payloads.append(UsageUpdatedPayload(turn_id=turn_id, input_tokens=0, output_tokens=0))
    elif case == "negative":
        payloads.append(UsageUpdatedPayload(turn_id=turn_id, input_tokens=-1))
    elif case == "wrong_turn":
        payloads.append(UsageUpdatedPayload(turn_id=uuid4(), input_tokens=10))
    payloads.append(TurnCompletedPayload(turn_id=turn_id, terminal_reason="end_turn"))

    async def on_event(_event: ConversationEvent) -> None:
        return None

    stream = _live(
        _stream(
            [
                _event(conversation_id, sequence, payload)
                for sequence, payload in enumerate(payloads, start=1)
            ]
        ),
        on_event,
    )
    with pytest.raises(AssertionError):
        await stream.collect_turn(turn_id, timeout=1.0, require_usage=True)


@pytest.mark.asyncio
async def test_collect_turn_raises_missing_usage_without_a_report() -> None:
    conversation_id = uuid4()
    turn_id = uuid4()

    async def on_event(_event: ConversationEvent) -> None:
        return None

    stream = _live(
        _stream(
            [_event(conversation_id, 1, TurnCompletedPayload(turn_id=turn_id, terminal_reason="x"))]
        ),
        on_event,
    )
    with pytest.raises(MissingUsage):
        await stream.collect_turn(turn_id, timeout=1.0, require_usage=True)


@pytest.mark.asyncio
async def test_collect_turn_records_missing_usage_in_the_report() -> None:
    conversation_id = uuid4()
    turn_id = uuid4()
    report = GateReport(gate="unit")

    async def on_event(_event: ConversationEvent) -> None:
        return None

    stream = _live(
        _stream(
            [_event(conversation_id, 1, TurnCompletedPayload(turn_id=turn_id, terminal_reason="x"))]
        ),
        on_event,
        report,
    )
    events = await stream.collect_turn(turn_id, timeout=1.0, require_usage=True)
    assert [event.type for event in events] == ["turn_completed"]
    assert len(report.usage_failures) == 1
    with pytest.raises(MissingUsage):
        report.raise_for_failures()


@pytest.mark.asyncio
async def test_collect_turn_still_fails_other_checks_with_a_report() -> None:
    conversation_id = uuid4()
    turn_id = uuid4()
    payload = TurnFailedPayload(turn_id=turn_id, error_code="provider_error", message="failed")

    async def on_event(_event: ConversationEvent) -> None:
        return None

    stream = _live(
        _stream([_event(conversation_id, 1, payload)]), on_event, GateReport(gate="unit")
    )
    with pytest.raises(AssertionError) as raised:
        await stream.collect_turn(turn_id, timeout=1.0, require_usage=True)
    assert not isinstance(raised.value, MissingUsage)


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.rules: list[Any] = []

    async def create_approval_rule(self, rule: Any) -> None:
        self.rules.append(rule)

    async def resolve_interaction(
        self, conversation_id: UUID, interaction_id: UUID, **kwargs: Any
    ) -> None:
        self.calls.append({"interaction_id": interaction_id, **kwargs})


def _approval(
    conversation_id: UUID,
    decisions: tuple[ApprovalDecision, ...],
    action: CommandApprovalAction | None = None,
) -> ConversationEvent:
    return _event(
        conversation_id,
        1,
        InteractionRequestedPayload(
            turn_id=uuid4(),
            interaction_id=uuid4(),
            kind=InteractionKind.APPROVAL,
            request=ApprovalRequestPayload(action=action, available_decisions=decisions),
        ),
    )


@pytest.mark.asyncio
async def test_resolver_prefers_an_offered_decision_and_falls_back() -> None:
    conversation_id = uuid4()
    client = _FakeClient()
    resolver = InteractionResolver(
        cast(Any, client), conversation_id, prefer=ApprovalDecision.ALLOW_SESSION
    )
    await resolver(
        _approval(conversation_id, (ApprovalDecision.ALLOW_ONCE, ApprovalDecision.ALLOW_SESSION))
    )
    await resolver(_approval(conversation_id, (ApprovalDecision.ALLOW_ONCE,)))
    assert [call["decision"] for call in client.calls] == [
        ApprovalDecision.ALLOW_SESSION,
        ApprovalDecision.ALLOW_ONCE,
    ]


@pytest.mark.asyncio
async def test_resolver_holds_approvals_for_a_rule() -> None:
    conversation_id = uuid4()
    client = _FakeClient()
    resolver = InteractionResolver(cast(Any, client), conversation_id, hold=True)
    await resolver(_approval(conversation_id, (ApprovalDecision.ALLOW_ONCE,)))
    assert client.calls == []
    assert len(resolver.approvals) == 1


@pytest.mark.asyncio
async def test_resolver_creates_a_conversation_rule_from_the_action() -> None:
    conversation_id = uuid4()
    client = _FakeClient()
    resolver = InteractionResolver(
        cast(Any, client), conversation_id, rule=ApprovalRuleDecision.ALLOW
    )
    action = CommandApprovalAction(argv=("python3 -c 'x'",))
    await resolver(_approval(conversation_id, (ApprovalDecision.ALLOW_ONCE,), action))
    rule = client.calls[0]["create_rule"]
    assert rule.decision is ApprovalRuleDecision.ALLOW
    assert rule.scope == ConversationRuleScope(conversation_id=conversation_id)
    assert rule.matcher == ExactArgvMatcher(argv=action.argv)
    assert rule_matcher(FileApprovalAction(path="a.txt", operation=FileOperation.CREATE)) == (
        ExactPathMatcher(path="a.txt", operation=FileOperation.CREATE)
    )


@pytest.mark.asyncio
async def test_resolver_applies_its_policy_only_to_the_target() -> None:
    conversation_id = uuid4()
    client = _FakeClient()
    resolver = InteractionResolver(
        cast(Any, client),
        conversation_id,
        rule=ApprovalRuleDecision.ALLOW,
        hold=True,
        target="live-abc-rule-allow.txt",
    )
    # Another tool's approval, with no action, is allowed once and makes no rule.
    await resolver(_approval(conversation_id, (ApprovalDecision.ALLOW_ONCE,)))
    assert len(client.calls) == 1
    assert client.calls[0]["decision"] is ApprovalDecision.ALLOW_ONCE
    assert client.calls[0]["create_rule"] is None
    # The step's own command is held for its rule.
    action = CommandApprovalAction(argv=("python3", "live-abc-rule-allow.txt"))
    await resolver(_approval(conversation_id, (ApprovalDecision.ALLOW_ONCE,), action))
    assert len(client.calls) == 1
    assert [resolver.targets(request) for request in resolver.approvals] == [False, True]


@pytest.mark.asyncio
async def test_resolver_rejects_a_rule_for_an_approval_without_action() -> None:
    conversation_id = uuid4()
    resolver = InteractionResolver(
        cast(Any, _FakeClient()), conversation_id, rule=ApprovalRuleDecision.DENY
    )
    with pytest.raises(AssertionError, match="no normalized action"):
        await resolver(_approval(conversation_id, (ApprovalDecision.DENY,)))


@pytest.mark.asyncio
async def test_resolver_creates_a_deny_rule_through_the_rules_endpoint() -> None:
    conversation_id = uuid4()
    client = _FakeClient()
    resolver = InteractionResolver(
        cast(Any, client),
        conversation_id,
        decision=ApprovalDecision.DENY,
        rule=ApprovalRuleDecision.DENY,
    )
    action = CommandApprovalAction(argv=("rm -rf build",))
    await resolver(_approval(conversation_id, (ApprovalDecision.DENY,), action))
    assert [rule.decision for rule in client.rules] == [ApprovalRuleDecision.DENY]
    assert client.calls[0]["decision"] is ApprovalDecision.DENY
    assert client.calls[0]["create_rule"] is None


def test_advertised_features_follow_the_probe() -> None:
    caps = HarnessCapabilities(
        kind=HarnessKind.CLAUDE,
        version="1",
        supports_steer=True,
        supports_mcp_servers=True,
        efforts=(HarnessEffortInfo(id="low"),),
        modes=(HarnessModeInfo(id="plan"),),
    )
    configuration = HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/w")
    assert advertised_features(caps, configuration) == {
        "steer",
        "interrupt",
        "mcp",
        "effort",
        "modes",
    }
    bare = caps.model_copy(update={"supports_interrupt": False, "efforts": (), "modes": ()})
    assert advertised_features(bare, configuration) == {"steer", "mcp"}


def test_format_reports_lists_every_step_and_usage_gap() -> None:
    report = GateReport(gate="tests/live/test_x.py::test_gate")
    report.verified("create")
    report.unverified("per-turn model", "no message model")
    report.skipped("queue", "prompts sent mid-turn steer")
    report.failed("cancel", AssertionError("the turn ended\n  with turn_completed"))
    report.failed("switch", AssertionError("x" * 400))
    report.usage_failures.append("turn 1: no usage")
    assert format_reports([report]) == [
        "tests/live/test_x.py::test_gate",
        "  verified   create",
        "  unverified per-turn model: no message model",
        "  skipped    queue: prompts sent mid-turn steer",
        "  failed     cancel: AssertionError: the turn ended with turn_completed",
        f"  failed     switch: AssertionError: {'x' * 281}...",
        "  no usage   turn 1: no usage",
    ]


def test_failed_steps_raise_together_with_missing_usage() -> None:
    report = GateReport(gate="unit")
    report.failed("rtk rewrite", AssertionError("rtk did not rewrite"))
    report.verified("warm resume")
    report.failed("cold resume", TimeoutError())
    report.usage_failures.append("turn 1: no usage")
    with pytest.raises(GateFailures) as raised:
        report.raise_for_failures()
    group = raised.value
    # An xfail(raises=MissingUsage) gate must still fail when a step failed.
    assert not isinstance(group, MissingUsage)
    assert str(group).startswith("live gate steps failed: rtk rewrite, cold resume")
    rtk, cold, usage = group.exceptions
    assert rtk.__notes__ == ["live gate step: rtk rewrite"]
    assert isinstance(cold, TimeoutError) and cold.__notes__ == ["live gate step: cold resume"]
    assert isinstance(usage, MissingUsage) and str(usage) == "turn 1: no usage"


def test_a_report_without_failures_raises_nothing() -> None:
    report = GateReport(gate="unit")
    report.verified("create")
    report.skipped("queue", "prompts sent mid-turn steer")
    report.raise_for_failures()
