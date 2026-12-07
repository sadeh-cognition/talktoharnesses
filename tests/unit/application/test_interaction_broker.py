"""InteractionBroker: auto policy, publication order, reconciliation."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from tests.runtime.memory_persistence import MemoryPersistence
from tests.unit.application.service_doubles import RecordingPublisher, grok_service

from talktoharnesses.application.interaction_broker import InteractionBroker
from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.domain import (
    ApprovalDecision,
    ApprovalRule,
    ApprovalRuleDecision,
    CommandApprovalAction,
    ExactArgvMatcher,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessKind,
    InteractionKind,
    PrincipalGlobalRuleScope,
)
from talktoharnesses.domain.enums import InteractionStatus
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import ApprovalRequestPayload, PendingInteraction
from talktoharnesses.domain.transitions import (
    ConversationState,
    cancel_interaction,
    request_interaction,
    start_turn,
    submit_turn,
)


def _now() -> datetime:
    return datetime(2026, 8, 8, 15, 30, 0, tzinfo=UTC)


class _NoReplayPersistence(MemoryPersistence):
    async def replay(
        self,
        conversation_id: UUID,
        after_sequence: int,
        event_count_limit: int,
        byte_limit: int,
    ) -> Sequence[ConversationEvent]:
        raise AssertionError("recovery must load the exact request event")


async def _seed_running_turn(
    p: MemoryPersistence, publisher: RecordingPublisher | None = None
) -> tuple[TalkToHarnessesService, UUID, UUID]:
    """A conversation with a running turn; returns its service, id and turn id."""
    service, _p, _publisher = grok_service(_now, p, publisher)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    harness = await service.create_harness("owner", name="h", configuration=config)
    # Seed capabilities so conversations are normal.
    await p.save_harness_probe(
        harness.id,
        "owner",
        HarnessCapabilities(kind=HarnessKind.GROK, version="1.0.0"),
        probed_at=_now(),
    )
    snap = await service.create_conversation("owner", harness.id)
    cid = snap.detail.conversation.id
    state = await p.get_snapshot(cid, "owner")
    queued = submit_turn(state, prompt="x", idempotency_key="t1", now=_now())
    running = start_turn(queued.state, now=_now())
    assert running.state.active_turn is not None
    await p.commit_facade_mutation(
        cid,
        "owner",
        state.conversation.version,
        running.state,
        (*queued.events, *running.events),
        commands=tuple(running.state.commands.values()),
    )
    return service, cid, running.state.active_turn.id


async def _service_with_open_interaction(
    publisher: RecordingPublisher,
) -> tuple[TalkToHarnessesService, MemoryPersistence, UUID, PendingInteraction]:
    """A service publishing to ``publisher`` whose running turn awaits an approval."""
    p = MemoryPersistence()
    service, cid, turn_id = await _seed_running_turn(p, publisher)
    state = await p.get_snapshot(cid, "owner")
    interaction = _interaction(cid, turn_id)
    requested = request_interaction(state, interaction, now=_now())
    await p.commit_facade_mutation(
        cid, "owner", state.conversation.version, requested.state, requested.events
    )
    return service, p, cid, interaction


def _rule(
    *,
    decision: ApprovalRuleDecision = ApprovalRuleDecision.ALLOW,
    argv: tuple[str, ...] = ("tool", "a"),
) -> ApprovalRule:
    return ApprovalRule(
        principal_id="owner",
        decision=decision,
        scope=PrincipalGlobalRuleScope(),
        matcher=ExactArgvMatcher(argv=argv),
        created_at=_now(),
        updated_at=_now(),
    )


def _interaction(
    cid: UUID,
    turn_id: UUID,
    *,
    argv: tuple[str, ...] = ("tool", "a"),
) -> PendingInteraction:
    return PendingInteraction(
        conversation_id=cid,
        turn_id=turn_id,
        kind=InteractionKind.APPROVAL,
        request=ApprovalRequestPayload(
            action=CommandApprovalAction(argv=argv),
            available_decisions=(
                ApprovalDecision.ALLOW_ONCE,
                ApprovalDecision.DENY,
                ApprovalDecision.CANCEL,
            ),
        ),
        created_at=_now(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rule_decision", "argv", "expected"),
    [
        (ApprovalRuleDecision.ALLOW, ("tool", "a"), ApprovalDecision.ALLOW_ONCE),
        (ApprovalRuleDecision.DENY, ("rm", "-rf", "/"), ApprovalDecision.DENY),
    ],
    ids=["allow-rule", "deny-rule"],
)
async def test_accept_request_publishes_before_auto_resolution(
    rule_decision: ApprovalRuleDecision, argv: tuple[str, ...], expected: ApprovalDecision
) -> None:
    p = MemoryPersistence()
    publisher = RecordingPublisher()
    _service, cid, turn_id = await _seed_running_turn(p)
    broker = InteractionBroker(p, publisher, clock=_now)
    await p.create_approval_rule(_rule(decision=rule_decision, argv=argv))
    interaction = _interaction(cid, turn_id, argv=argv)

    await broker.accept_request(
        cid,
        interaction,
        provider_correlation={"json_rpc_request_id": "1"},
    )

    types = [e.type for e in publisher.events]
    assert "interaction_requested" in types
    assert "interaction_resolved" in types
    assert types.index("interaction_requested") < types.index("interaction_resolved")
    # The matching rule resolves it automatically.
    resolved = next(e for e in publisher.events if e.type == "interaction_resolved")
    assert resolved.payload.automatic is True  # type: ignore[attr-defined]
    assert resolved.payload.decision is expected  # type: ignore[attr-defined]
    # Answer command released after publish.
    commands = [c for c in p.commands.values() if c.kind.value == "answer_interaction"]
    assert len(commands) == 1
    assert p.interaction_meta[interaction.id].get("released_at") is not None


@pytest.mark.asyncio
async def test_publisher_failure_on_request_leaves_unevaluated() -> None:
    p = MemoryPersistence()
    publisher = RecordingPublisher()
    publisher.fail_on.add("interaction_requested")
    _service, cid, turn_id = await _seed_running_turn(p)
    broker = InteractionBroker(p, publisher, clock=_now)
    await p.create_approval_rule(_rule())
    interaction = _interaction(cid, turn_id)
    await broker.accept_request(cid, interaction)
    # Request committed but policy not evaluated.
    assert p.interaction_meta[interaction.id].get("policy_evaluated_at") is None
    assert not any(e.type == "interaction_resolved" for e in publisher.events)
    # Still open for manual answer.
    assert interaction.id in (await p.get_worker_snapshot(cid)).interactions


@pytest.mark.asyncio
async def test_duplicate_request_republishes_before_policy_evaluation() -> None:
    p = MemoryPersistence()
    publisher = RecordingPublisher()
    publisher.fail_on.add("interaction_requested")
    _service, cid, turn_id = await _seed_running_turn(p)
    broker = InteractionBroker(p, publisher, clock=_now)
    interaction = _interaction(cid, turn_id)
    await p.create_approval_rule(_rule())

    await broker.accept_request(cid, interaction)
    publisher.fail_on.clear()
    await broker.accept_request(cid, interaction)

    assert [event.type for event in publisher.events] == [
        "interaction_requested",
        "interaction_resolved",
    ]


@pytest.mark.asyncio
async def test_duplicate_evaluated_no_match_is_not_re_evaluated() -> None:
    p = MemoryPersistence()
    publisher = RecordingPublisher()
    _service, cid, turn_id = await _seed_running_turn(p)
    broker = InteractionBroker(p, publisher, clock=_now)
    interaction = _interaction(cid, turn_id)
    await broker.accept_request(cid, interaction)
    published_before_retry = tuple(publisher.events)
    await p.create_approval_rule(_rule())

    await broker.accept_request(cid, interaction)

    assert tuple(publisher.events) == published_before_retry
    assert not any(event.type == "interaction_resolved" for event in publisher.events)
    assert interaction.id not in p.interaction_answers


@pytest.mark.asyncio
async def test_reconcile_loads_exact_stored_request_event() -> None:
    p = _NoReplayPersistence()
    publisher = RecordingPublisher()
    publisher.fail_on.add("interaction_requested")
    _service, cid, turn_id = await _seed_running_turn(p)
    interaction = _interaction(cid, turn_id)
    await InteractionBroker(p, publisher, clock=_now).accept_request(cid, interaction)

    healthy = RecordingPublisher()
    await InteractionBroker(p, healthy, clock=_now).reconcile_on_startup()

    assert [event.type for event in healthy.events] == ["interaction_requested"]


@pytest.mark.asyncio
async def test_no_match_marks_evaluated_without_resolution() -> None:
    p = MemoryPersistence()
    publisher = RecordingPublisher()
    _service, cid, turn_id = await _seed_running_turn(p)
    broker = InteractionBroker(p, publisher, clock=_now)
    interaction = _interaction(cid, turn_id)
    await broker.accept_request(cid, interaction)
    assert any(e.type == "interaction_requested" for e in publisher.events)
    assert not any(e.type == "interaction_resolved" for e in publisher.events)
    assert p.interaction_meta[interaction.id].get("policy_evaluated_at") is not None


@pytest.mark.asyncio
async def test_reconcile_releases_unreleased_after_publish_failure() -> None:
    # The service's first resolve publishes into a failing publisher.
    fail_pub = RecordingPublisher()
    fail_pub.fail_on.add("interaction_resolved")
    service, p, cid, interaction = await _service_with_open_interaction(fail_pub)
    with pytest.raises(RuntimeError):
        await service.resolve_interaction(
            "owner",
            cid,
            interaction.id,
            decision=ApprovalDecision.ALLOW_ONCE,
        )
    assert p.interaction_meta[interaction.id].get("released_at") is None

    # Recover with healthy publisher via reconcile.
    good = RecordingPublisher()
    broker = InteractionBroker(p, good, clock=_now)
    await broker.reconcile_on_startup()
    assert p.interaction_meta[interaction.id].get("released_at") is not None
    assert any(e.type == "interaction_resolved" for e in good.events)
    commands = [c for c in p.commands.values() if c.kind.value == "answer_interaction"]
    assert len(commands) == 1


@pytest.mark.asyncio
async def test_duplicate_manual_resolve_returns_same_command() -> None:
    publisher = RecordingPublisher()
    service, p, cid, interaction = await _service_with_open_interaction(publisher)
    first = await service.resolve_interaction(
        "owner",
        cid,
        interaction.id,
        decision=ApprovalDecision.ALLOW_ONCE,
    )
    second = await service.resolve_interaction(
        "owner",
        cid,
        interaction.id,
        decision=ApprovalDecision.DENY,
    )
    assert first.id == second.id
    assert first.kind.value == "answer_interaction"
    assert any(e.type == "interaction_resolved" for e in publisher.events)
    assert p.interaction_answers[interaction.id].decision is ApprovalDecision.ALLOW_ONCE


@pytest.mark.asyncio
async def test_create_and_allow_creates_rule_and_command() -> None:
    service, p, cid, interaction = await _service_with_open_interaction(RecordingPublisher())
    rule = _rule()
    cmd = await service.resolve_interaction(
        "owner",
        cid,
        interaction.id,
        decision=ApprovalDecision.ALLOW_ONCE,
        create_rule=rule,
    )
    assert cmd.kind.value == "answer_interaction"
    assert rule.id in p.approval_rules
    audits = await service.list_interaction_audits("owner")
    assert len(audits.items) == 1
    assert audits.items[0].deciding_rule_id == rule.id


@pytest.mark.asyncio
async def test_concurrent_manual_resolves_single_winner() -> None:
    publisher = RecordingPublisher()
    service, p, cid, interaction = await _service_with_open_interaction(publisher)

    async def _resolve(decision: ApprovalDecision):
        return await service.resolve_interaction(
            "owner",
            cid,
            interaction.id,
            decision=decision,
        )

    results = await asyncio.gather(
        _resolve(ApprovalDecision.ALLOW_ONCE),
        _resolve(ApprovalDecision.DENY),
        return_exceptions=True,
    )
    commands = [r for r in results if not isinstance(r, BaseException)]
    assert len(commands) >= 1
    ids = {c.id for c in commands}
    assert len(ids) == 1
    assert p.interaction_answers[interaction.id].decision in {
        ApprovalDecision.ALLOW_ONCE,
        ApprovalDecision.DENY,
    }
    # Single resolution event for the winner.
    assert sum(1 for e in publisher.events if e.type == "interaction_resolved") == 1


@pytest.mark.asyncio
async def test_manual_only_request_not_auto_resolved() -> None:
    p = MemoryPersistence()
    publisher = RecordingPublisher()
    _service, cid, turn_id = await _seed_running_turn(p)
    broker = InteractionBroker(p, publisher, clock=_now)
    await p.create_approval_rule(_rule(argv=("anything",)))
    interaction = PendingInteraction(
        conversation_id=cid,
        turn_id=turn_id,
        kind=InteractionKind.APPROVAL,
        request=ApprovalRequestPayload(
            summary="display only",
            available_decisions=(ApprovalDecision.ALLOW_ONCE, ApprovalDecision.DENY),
        ),
        created_at=_now(),
    )
    await broker.accept_request(cid, interaction)
    assert not any(e.type == "interaction_resolved" for e in publisher.events)
    assert p.interaction_meta[interaction.id].get("policy_evaluated_at") is not None


class _CountingSnapshots(MemoryPersistence):
    def __init__(self) -> None:
        super().__init__()
        self.worker_snapshots = 0

    async def get_worker_snapshot(self, conversation_id: UUID) -> ConversationState:
        self.worker_snapshots += 1
        return await super().get_worker_snapshot(conversation_id)


@pytest.mark.asyncio
async def test_interrupt_cancels_only_open_interactions_reading_snapshot_once() -> None:
    p = _CountingSnapshots()
    publisher = RecordingPublisher()
    _service, cid, turn_id = await _seed_running_turn(p)
    broker = InteractionBroker(p, publisher, clock=_now)
    closed, first, second = (
        _interaction(cid, turn_id, argv=("tool", name)) for name in ("closed", "one", "two")
    )
    state = await p.get_snapshot(cid, "owner")
    for interaction in (closed, first, second):
        requested = request_interaction(state, interaction, now=_now())
        await p.commit_facade_mutation(
            cid, "owner", state.conversation.version, requested.state, requested.events
        )
        state = requested.state
    cancelled = cancel_interaction(state, interaction_id=closed.id, now=_now())
    await p.commit_facade_mutation(
        cid, "owner", state.conversation.version, cancelled.state, cancelled.events
    )
    p.worker_snapshots = 0

    await broker.cancel_open_for_interrupt(cid)

    # One read to find the open ones; each winning cancellation carries its own
    # committed state forward and the closed interaction costs nothing.
    assert p.worker_snapshots == 1
    resolved = [
        event.payload.interaction_id  # type: ignore[attr-defined]
        for event in publisher.events
        if event.type == "interaction_resolved"
    ]
    assert sorted(resolved) == sorted((first.id, second.id))
    after = await p.get_worker_snapshot(cid)
    assert all(
        after.interactions[i.id].status is InteractionStatus.CANCELLED
        for i in (closed, first, second)
    )


@pytest.mark.asyncio
async def test_resolve_manual_race_loser_publishes_winning_event() -> None:
    """When another writer resolves first after ``resolve_manual`` reads the
    snapshot, the loser must publish the winning stored event, not its own
    uncommitted rejection."""

    class _RacingPersistence(MemoryPersistence):
        def __init__(self, interaction_id: UUID) -> None:
            super().__init__()
            self.winning_broker: InteractionBroker | None = None
            self._interaction_id = interaction_id
            self._raced = True

        async def get_snapshot(self, conversation_id: UUID, owner_id: str) -> ConversationState:
            snap = await super().get_snapshot(conversation_id, owner_id)
            if not self._raced and self.winning_broker is not None:
                self._raced = True
                # Commit a winning DENY before the caller reaches commit_interaction_resolution.
                await self.winning_broker.resolve_manual(
                    owner_id,
                    conversation_id,
                    self._interaction_id,
                    decision=ApprovalDecision.DENY,
                )
            return snap

    winner_publisher = RecordingPublisher()
    loser_publisher = RecordingPublisher()
    iid = uuid4()
    p = _RacingPersistence(iid)
    winner_broker = InteractionBroker(p, winner_publisher, clock=_now)
    p.winning_broker = winner_broker
    loser_broker = InteractionBroker(p, loser_publisher, clock=_now)
    _service, cid, turn_id = await _seed_running_turn(p)
    interaction = _interaction(cid, turn_id, argv=("git", "push")).model_copy(update={"id": iid})
    p._raced = True
    await winner_broker.accept_request(cid, interaction)
    winner_publisher.events.clear()
    p._raced = False

    await loser_broker.resolve_manual(
        "owner",
        cid,
        iid,
        decision=ApprovalDecision.ALLOW_ONCE,
    )

    resolved_events = [e for e in loser_publisher.events if e.type == "interaction_resolved"]
    assert len(resolved_events) == 1
    assert resolved_events[0].payload.decision is ApprovalDecision.DENY  # type: ignore[attr-defined]
    assert (
        resolved_events[0].event_id
        == [e for e in winner_publisher.events if e.type == "interaction_resolved"][0].event_id
    )
