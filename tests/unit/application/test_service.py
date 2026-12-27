"""TalkToHarnessesService facade tests (no Django-Ninja)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tests.runtime.fakes import FakeAdapter
from tests.runtime.memory_persistence import MemoryPersistence
from tests.unit.application.service_doubles import (
    GrokProbeAdapter,
    RecordingPublisher,
    grok_service,
)
from tth_types.credentials import CredentialStatus
from tth_types.sandbox import SandboxPolicyRef, SandboxStatus

from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.domain import (
    ApprovalDecision,
    ApprovalRule,
    ApprovalRuleDecision,
    ConversationRuleScope,
    DomainError,
    ErrorCode,
    ExactArgvMatcher,
    ExecutableRuleScope,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessInstanceRuleScope,
    HarnessKind,
    InteractionKind,
    TurnStatus,
    UserRuleScope,
)
from talktoharnesses.domain.enums import CommandKind, CommandStatus
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import (
    ApprovalRequestPayload,
    Command,
    PendingInteraction,
    SwitchHarnessPayload,
)
from talktoharnesses.domain.transitions import (
    ConversationState,
    complete_turn,
    register_activity,
    request_interaction,
    start_turn,
    submit_turn,
)
from talktoharnesses.providers.registry import AdapterRegistry
from talktoharnesses.runtime.manager import RuntimeManager
from talktoharnesses.runtime.policy import RuntimePolicy


def _now() -> datetime:
    return datetime(2026, 8, 8, 15, 0, 0, tzinfo=UTC)


class _FailResolutionOncePublisher(RecordingPublisher):
    def __init__(self) -> None:
        super().__init__()
        self._failed = False

    async def publish(self, events: Sequence[ConversationEvent]) -> None:
        if not self._failed and any(event.type == "interaction_resolved" for event in events):
            self._failed = True
            raise RuntimeError("publisher unavailable")
        await super().publish(events)


@pytest.mark.asyncio
async def test_start_stop_idempotent() -> None:
    service, _p, publisher = grok_service(_now)
    await service.start("worker-1")
    await service.start("worker-1")
    assert publisher.started is True
    await service.stop()
    await service.stop()
    assert publisher.stopped is True


@pytest.mark.asyncio
async def test_harness_create_probe_and_owner_isolation() -> None:
    service, _p, _pub = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner-a", name="local", configuration=config)
    assert h.owner_id == "owner-a"
    probe = await service.probe_harness("owner-a", h.id)
    assert probe.capabilities.version == "1.0.0"
    caps = await service.get_harness_capabilities("owner-a", h.id)
    assert caps.capabilities.version == "1.0.0"
    with pytest.raises(DomainError) as exc:
        await service.get_harness("owner-b", h.id)
    assert exc.value.code is ErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_harness_sandbox_reads_and_prepares_through_the_sandbox_layer() -> None:
    service, _p, _pub = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner-a", name="local", configuration=config)
    # Without a sandbox layer the harness runs where the proxy does.
    assert await service.get_harness_sandbox("owner-a", h.id) == SandboxStatus(state="unsandboxed")

    seen: list[tuple[str, HarnessConfiguration]] = []

    def reader(action: str, state: str) -> Any:
        async def read(configuration: HarnessConfiguration) -> SandboxStatus:
            seen.append((action, configuration))
            return SandboxStatus.model_validate({"state": state})

        return read

    service._sandbox_status = reader("status", "ready")
    service._prepare_sandbox = reader("prepare", "preparing")
    assert await service.prepare_harness_sandbox("owner-a", h.id) == SandboxStatus(
        state="preparing"
    )
    assert await service.get_harness_sandbox("owner-a", h.id) == SandboxStatus(state="ready")
    assert seen == [("prepare", h.configuration), ("status", h.configuration)]
    with pytest.raises(DomainError) as exc:
        await service.prepare_harness_sandbox("owner-b", h.id)
    assert exc.value.code is ErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_credentials_are_read_through_the_sandbox_layer() -> None:
    service, _p, _pub = grok_service(_now)
    # Without a sandbox layer no credential is resolved for any kind.
    assert await service.list_credentials() == ()

    status = CredentialStatus(
        kind=HarnessKind.GROK,
        state="authenticated",
        source="api_key",
        login_file=".grok/auth.json",
        api_key_variables=("XAI_API_KEY",),
    )

    async def read() -> tuple[CredentialStatus, ...]:
        return (status,)

    service._credentials = read
    assert await service.list_credentials() == (status,)


@pytest.mark.asyncio
async def test_harness_create_refuses_an_isolation_key_without_policy_sandboxes() -> None:
    """Without a policy store every harness of a kind shares one endpoint."""
    service, _p, _pub = grok_service(_now)
    config = HarnessConfiguration(
        kind=HarnessKind.GROK,
        working_directory="/tmp/ws",
        sandbox_policy=SandboxPolicyRef(id=uuid4(), revision=1),
        isolation_key="person-1",
    )
    with pytest.raises(DomainError, match="isolation is not configured") as exc:
        await service.create_harness("owner-a", name="local", configuration=config)
    assert exc.value.code is ErrorCode.INVALID_STATE


@pytest.mark.asyncio
async def test_conversation_create_metadata_and_soft_delete() -> None:
    service, _p, publisher = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner", name="h", configuration=config)
    snap = await service.create_conversation("owner", h.id, title="Hello")
    assert snap.detail.conversation.display_title == "Hello"
    assert snap.sequence == 0

    pinned = await service.pin_conversation("owner", snap.detail.conversation.id)
    assert pinned.detail.conversation.pinned_at is not None
    assert any(e.type == "conversation_metadata_changed" for e in publisher.events)

    await service.soft_delete_conversation("owner", snap.detail.conversation.id)
    with pytest.raises(DomainError) as exc:
        await service.get_conversation("owner", snap.detail.conversation.id)
    assert exc.value.code is ErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_conversation_detail_reports_the_binding_harness_and_policy() -> None:
    """The detail carries what a client needs to resume without a harness record.

    A conversation outlives the harness it was opened on, so a client resuming
    one cannot read the harness for its identity or its approval policy. Both
    live on the binding, and the detail is where they are published.
    """
    service, _p, _publisher = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws", yolo=True)
    h = await service.create_harness("owner", name="h", configuration=config)
    snap = await service.create_conversation("owner", h.id)
    conversation_id = snap.detail.conversation.id

    assert snap.detail.harness_id == h.id
    assert snap.detail.yolo is True

    await service.delete_harness("owner", h.id)

    resumed = await service.get_conversation("owner", conversation_id)
    assert resumed.detail.harness_id == h.id
    assert resumed.detail.yolo is True
    assert resumed.detail.harness_kind is HarnessKind.GROK


@pytest.mark.asyncio
async def test_submit_turn_idempotency() -> None:
    service, _p, publisher = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner", name="h", configuration=config)
    snap = await service.create_conversation("owner", h.id)
    cid = snap.detail.conversation.id

    with pytest.raises(DomainError):
        await service.submit_turn("owner", cid, prompt="x", idempotency_key="")

    first = await service.submit_turn("owner", cid, prompt="hello", idempotency_key="k1")
    assert first.turn.status is TurnStatus.QUEUED
    n_events = len(publisher.events)

    again = await service.submit_turn("owner", cid, prompt="hello", idempotency_key="k1")
    assert again.command.id == first.command.id
    assert len(publisher.events) == n_events

    with pytest.raises(DomainError) as exc:
        await service.submit_turn("owner", cid, prompt="different", idempotency_key="k1")
    assert exc.value.code is ErrorCode.IDEMPOTENCY_CONFLICT


@pytest.mark.asyncio
async def test_a_submitted_turn_is_claimed_without_waiting_for_the_poll() -> None:
    """The service and its worker share a process: a submit wakes the claim loop."""
    service, p, _pub = grok_service(_now)
    service.processor._poll_interval = 30.0
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner", name="h", configuration=config)
    cid = (await service.create_conversation("owner", h.id)).detail.conversation.id
    await service.start("worker-1")
    try:
        # The loop's first claim finds nothing and it settles into its poll.
        await asyncio.sleep(0.05)
        submitted = await service.submit_turn("owner", cid, prompt="hello", idempotency_key="k1")

        async def claimed() -> None:
            while p.commands[submitted.command.id].status is CommandStatus.ACCEPTED:
                await asyncio.sleep(0.005)

        await asyncio.wait_for(claimed(), timeout=2)
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_new_commands_are_refused_while_worker_lease_is_lost() -> None:
    service, p, _pub = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner", name="h", configuration=config)
    cid = (await service.create_conversation("owner", h.id)).detail.conversation.id
    await service.start("worker-1")
    assert service.coordinator.ready_for_work is True
    await service.coordinator._on_worker_lease_lost()

    with pytest.raises(DomainError) as exc:
        await service.submit_turn("owner", cid, prompt="hello", idempotency_key="k1")
    assert exc.value.code is ErrorCode.WORKER_UNAVAILABLE
    assert exc.value.details["readiness"]["worker_lease"] is False
    assert exc.value.details["retry_after_seconds"] == RuntimePolicy().lease_renewal_interval
    state = await p.get_snapshot(cid, "owner")
    assert state.commands == {}

    # A retry of a submission accepted before the outage still replays.
    accepted = submit_turn(state, prompt="hello", idempotency_key="k0", now=_now())
    assert accepted.command is not None
    await p.commit_facade_mutation(
        cid,
        "owner",
        state.conversation.version,
        accepted.state,
        accepted.events,
        commands=(accepted.command,),
    )
    replay = await service.submit_turn("owner", cid, prompt="hello", idempotency_key="k0")
    assert replay.command.id == accepted.command.id
    await service.stop()


@pytest.mark.asyncio
async def test_interrupt_persists_command() -> None:
    service, p, _pub = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner", name="h", configuration=config)
    snap = await service.create_conversation("owner", h.id)
    cid = snap.detail.conversation.id
    # Force an active turn via domain transitions + persistence.
    state = await p.get_snapshot(cid, "owner")
    r = submit_turn(state, prompt="go", idempotency_key="s1", now=_now())
    r = start_turn(r.state, now=_now())
    await p.commit_facade_mutation(
        cid, "owner", state.conversation.version, r.state, r.events, commands=()
    )
    # Re-store commands from submit for claimability is optional for interrupt path.
    cmd = await service.interrupt("owner", cid, idempotency_key="int-1")
    assert cmd.kind.value == "interrupt"
    assert cmd.target_turn_id == r.state.active_turn.id  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_resolution_retry_republishes_before_releasing_command() -> None:
    service, p, publisher = grok_service(_now, publisher=_FailResolutionOncePublisher())
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    harness = await service.create_harness("owner", name="h", configuration=config)
    snapshot = await service.create_conversation("owner", harness.id)
    conversation_id = snapshot.detail.conversation.id
    state = await p.get_snapshot(conversation_id, "owner")
    queued = submit_turn(state, prompt="x", idempotency_key="a", now=_now())
    running = start_turn(queued.state, now=_now())
    interaction = PendingInteraction(
        conversation_id=conversation_id,
        turn_id=running.state.active_turn.id,  # type: ignore[union-attr]
        kind=InteractionKind.APPROVAL,
        request=ApprovalRequestPayload(
            available_decisions=(ApprovalDecision.ALLOW_ONCE, ApprovalDecision.CANCEL)
        ),
        created_at=_now(),
    )
    requested = request_interaction(running.state, interaction, now=_now())
    await p.commit_facade_mutation(
        conversation_id,
        "owner",
        state.conversation.version,
        requested.state,
        (*queued.events, *running.events, *requested.events),
    )

    with pytest.raises(RuntimeError, match="publisher unavailable"):
        await service.resolve_interaction(
            "owner",
            conversation_id,
            interaction.id,
            decision=ApprovalDecision.ALLOW_ONCE,
        )
    assert p.interaction_meta[interaction.id].get("released_at") is None

    command = await service.resolve_interaction(
        "owner",
        conversation_id,
        interaction.id,
        decision=ApprovalDecision.ALLOW_ONCE,
    )

    assert command.kind.value == "answer_interaction"
    assert [event.type for event in publisher.events] == ["interaction_resolved"]


@pytest.mark.asyncio
async def test_interrupt_cancellations_are_audited_without_answer_commands() -> None:
    service, p, publisher = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    harness = await service.create_harness("owner", name="h", configuration=config)
    snapshot = await service.create_conversation("owner", harness.id)
    conversation_id = snapshot.detail.conversation.id
    state = await p.get_snapshot(conversation_id, "owner")
    queued = submit_turn(state, prompt="x", idempotency_key="a", now=_now())
    running = start_turn(queued.state, now=_now())
    first = PendingInteraction(
        conversation_id=conversation_id,
        turn_id=running.state.active_turn.id,  # type: ignore[union-attr]
        kind=InteractionKind.APPROVAL,
        request=ApprovalRequestPayload(available_decisions=(ApprovalDecision.CANCEL,)),
        created_at=_now(),
    )
    requested = request_interaction(running.state, first, now=_now())
    second = first.model_copy(update={"id": uuid4()})
    requested_again = request_interaction(requested.state, second, now=_now())
    await p.commit_facade_mutation(
        conversation_id,
        "owner",
        state.conversation.version,
        requested_again.state,
        (*queued.events, *running.events, *requested.events, *requested_again.events),
    )

    await service._broker.cancel_open_for_interrupt(conversation_id)

    assert len(p.interaction_audits) == 2
    assert all(
        answer.decision is ApprovalDecision.CANCEL for answer in p.interaction_answers.values()
    )
    assert all(command.kind.value != "answer_interaction" for command in p.commands.values())
    assert await p.list_unreleased_resolutions() == ()
    assert [event.type for event in publisher.events] == [
        "interaction_resolved",
        "interaction_resolved",
    ]


@pytest.mark.asyncio
async def test_list_search_and_history_pages() -> None:
    service, p, _pub = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner", name="h", configuration=config)
    snap = await service.create_conversation("owner", h.id, title="Searchable Title")
    cid = snap.detail.conversation.id
    # Seed search document via message index.
    from talktoharnesses.domain.enums import MessageRole
    from talktoharnesses.domain.models import Message

    msg = Message(
        turn_id=uuid4(),
        role=MessageRole.USER,
        text="needle-token",
        created_at=_now(),
    )
    p.messages[cid] = {msg.id: msg}
    p._refresh_search(p.states[cid])

    found = await service.search_conversations("owner", "needle-token")
    assert len(found.items) == 1
    listed = await service.list_conversations("owner")
    assert len(listed.items) == 1
    turns = await service.page_turns("owner", cid)
    assert turns.items == ()
    replay = await service.replay_events("owner", cid, after_sequence=0)
    assert replay == ()


@pytest.mark.asyncio
async def test_turn_summaries_and_conversation_usage_over_memory_persistence() -> None:
    from talktoharnesses.domain import TokenCounts, TurnSummaryQuery
    from talktoharnesses.domain.events import CostUpdatedPayload, UsageUpdatedPayload

    service, p, _pub = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws", model="g")
    h = await service.create_harness("owner", name="h", configuration=config)
    cid = (await service.create_conversation("owner", h.id)).detail.conversation.id
    result = await service.submit_turn("owner", cid, prompt="Find the NEEDLE", idempotency_key="k")
    turn_id = result.turn.id
    p._apply_events_to_projections(
        cid,
        [
            ConversationEvent(
                conversation_id=cid,
                sequence=90 + index,
                timestamp=_now(),
                type=payload.type,
                payload=payload,
            )
            for index, payload in enumerate(
                (
                    UsageUpdatedPayload(turn_id=turn_id, input_tokens=7, output_tokens=2),
                    CostUpdatedPayload(turn_id=turn_id, cost="0.02", currency="USD"),
                )
            )
        ],
    )

    def query(**fields: Any) -> TurnSummaryQuery:
        return TurnSummaryQuery(conversation_ids=(cid, uuid4()), **fields)

    page = await service.query_turn_summaries("owner", query(text="needle"))
    [summary] = page.items
    assert (summary.id, summary.prompt, summary.model) == (turn_id, "Find the NEEDLE", "g")
    assert summary.usage is not None and summary.usage.cost == Decimal("0.02")
    assert summary.conversation_title
    assert summary.harness_kind is HarnessKind.GROK and page.has_more is False
    assert (await service.query_turn_summaries("owner", query(text="hay"))).items == ()
    assert (await service.query_turn_summaries("other", query())).items == ()
    assert (await service.query_turn_summaries("owner", query(before=_now()))).items == ()

    [usage] = await service.conversation_usage("owner", [cid, uuid4()])
    assert usage.turns == 1
    assert usage.tokens == TokenCounts(input_tokens=7, output_tokens=2)
    assert [(cost.currency, cost.amount) for cost in usage.costs] == [("USD", "0.02")]
    assert usage.uncosted_tokens == TokenCounts()
    assert await service.conversation_usage("owner", []) == ()
    with pytest.raises(DomainError) as excinfo:
        await service.conversation_usage("owner", [uuid4() for _ in range(201)])
    assert excinfo.value.code is ErrorCode.INVALID_STATE
    many = TurnSummaryQuery(conversation_ids=tuple(uuid4() for _ in range(1001)))
    with pytest.raises(DomainError) as excinfo:
        await service.query_turn_summaries("owner", many)
    assert excinfo.value.code is ErrorCode.INVALID_STATE


@pytest.mark.asyncio
async def test_rule_facade_projection_matches_persistence_projection() -> None:
    from talktoharnesses.domain import PrincipalGlobalRuleScope

    service, _p, _pub = grok_service(_now)
    rule = ApprovalRule(
        principal_id="owner",
        decision=ApprovalRuleDecision.ALLOW,
        scope=PrincipalGlobalRuleScope(),
        matcher=ExactArgvMatcher(argv=("echo",)),
        created_at=_now(),
        updated_at=_now(),
    )
    created = await service.create_approval_rule("owner", rule)
    listed = await service.list_approval_rules("owner")
    got = await service.get_approval_rule("owner", created.id)
    assert created.model_dump() == got.model_dump()
    assert listed.items[0].model_dump() == created.model_dump()
    # Facade returns shared wire models, not ORM.
    assert created.__class__.__name__ == "ApprovalRuleProjection"


@pytest.mark.asyncio
async def test_rule_scopes_are_owner_scoped_before_create_and_replace() -> None:
    from talktoharnesses.domain import PrincipalGlobalRuleScope

    service, _p, _pub = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    owned_harness = await service.create_harness("owner", name="owned", configuration=config)
    foreign_harness = await service.create_harness("foreign", name="foreign", configuration=config)
    foreign_conversation = await service.create_conversation("foreign", foreign_harness.id)
    base = ApprovalRule(
        principal_id="owner",
        decision=ApprovalRuleDecision.ALLOW,
        scope=PrincipalGlobalRuleScope(),
        matcher=ExactArgvMatcher(argv=("echo",)),
        created_at=_now(),
        updated_at=_now(),
    )
    await service.create_approval_rule("owner", base)

    with pytest.raises(DomainError) as exc_info:
        await service.create_approval_rule(
            "owner",
            base.model_copy(
                update={
                    "id": uuid4(),
                    "scope": ConversationRuleScope(
                        conversation_id=foreign_conversation.detail.conversation.id
                    ),
                }
            ),
        )
    assert exc_info.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(DomainError) as missing_exc:
        await service.create_approval_rule(
            "owner",
            base.model_copy(
                update={
                    "id": uuid4(),
                    "scope": ConversationRuleScope(conversation_id=uuid4()),
                }
            ),
        )
    assert missing_exc.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(DomainError) as harness_exc:
        await service.replace_approval_rule(
            "owner",
            base.model_copy(
                update={"scope": HarnessInstanceRuleScope(harness_instance_id=foreign_harness.id)}
            ),
        )
    assert harness_exc.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(DomainError):
        await service.create_approval_rule(
            "owner",
            base.model_copy(update={"id": uuid4(), "scope": UserRuleScope(user_id="foreign")}),
        )

    await service.create_approval_rule(
        "owner",
        base.model_copy(
            update={
                "id": uuid4(),
                "scope": HarnessInstanceRuleScope(harness_instance_id=owned_harness.id),
            }
        ),
    )


@pytest.mark.asyncio
async def test_executable_rule_scope_is_strictly_resolved(tmp_path: Path) -> None:
    service, _p, _pub = grok_service(_now)
    executable = tmp_path / "tool"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o700)
    link = tmp_path / "tool-link"
    link.symlink_to(executable)
    rule = ApprovalRule(
        principal_id="owner",
        decision=ApprovalRuleDecision.ALLOW,
        scope=ExecutableRuleScope(resolved_executable=str(link)),
        matcher=ExactArgvMatcher(argv=("tool",)),
        created_at=_now(),
        updated_at=_now(),
    )

    created = await service.create_approval_rule("owner", rule)

    assert isinstance(created.scope, ExecutableRuleScope)
    assert created.scope.resolved_executable == str(executable)


@pytest.mark.asyncio
async def test_cross_owner_uuid_is_not_found() -> None:
    service, _p, _pub = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner-a", name="h", configuration=config)
    snap = await service.create_conversation("owner-a", h.id)
    with pytest.raises(DomainError) as exc:
        await service.submit_turn(
            "owner-b",
            snap.detail.conversation.id,
            prompt="x",
            idempotency_key="k",
        )
    assert exc.value.code is ErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_queued_prompt_steer_readiness_and_history_pages() -> None:
    service, _p, _pub = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner", name="h", configuration=config)
    snap = await service.create_conversation("owner", h.id)
    cid = snap.detail.conversation.id

    assert service.started is False
    assert service.coordinator is not None
    assert service.publisher is not None
    ready_bits = service.readiness_snapshot()
    assert "probe_fresh" in ready_bits
    assert await service.is_ready() is False

    await service.submit_turn("owner", cid, prompt="queued-1", idempotency_key="q1")
    edited = await service.edit_queued_prompt("owner", cid, prompt="queued-2")
    assert edited.detail.conversation.id == cid
    cancelled = await service.cancel_queued_prompt("owner", cid)
    assert cancelled is not None

    with pytest.raises(DomainError):
        await service.steer("owner", cid, prompt="nudge", idempotency_key="   ")

    messages = await service.page_messages("owner", cid)
    tools = await service.page_tools("owner", cid)
    plans = await service.page_plans("owner", cid)
    activity = await service.page_activity("owner", cid)
    pending = await service.list_pending_interactions("owner", cid)
    assert len(messages.items) >= 1
    assert tools.items == ()
    assert plans.items == ()
    assert activity.items == ()
    assert pending.items == ()

    hw = await service.get_high_water_sequence("owner", cid)
    assert hw >= 0
    stream_hw = await service.get_stream_high_water_sequence("owner", cid)
    assert stream_hw >= 0
    stream_snap = await service.get_stream_snapshot("owner", cid)
    assert stream_snap.detail.conversation.id == cid
    # One high-water read serves as the ownership check and the replay bound.
    replayed_hw, replay = await service.replay_stream("owner", cid, after_sequence=0)
    assert replayed_hw == stream_hw
    assert isinstance(replay, (tuple, list))
    assert await service.replay_stream("owner", cid, after_sequence=stream_hw) == (stream_hw, ())
    assert await service.replay_stream("owner", cid, after_sequence=stream_hw + 1) == (
        stream_hw,
        (),
    )
    assert await service.replay_events("owner", cid, after_sequence=hw) == ()
    with pytest.raises(DomainError):
        await service.replay_stream("intruder", cid, after_sequence=0)


@pytest.mark.asyncio
async def test_conversation_metadata_retention_and_probe_views() -> None:
    service, _p, _pub = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner", name="h", configuration=config)
    snap = await service.create_conversation("owner", h.id)
    cid = snap.detail.conversation.id

    await service.archive_conversation("owner", cid)
    await service.unarchive_conversation("owner", cid)
    await service.pin_conversation("owner", cid)
    await service.unpin_conversation("owner", cid)
    until = datetime(2026, 9, 1, tzinfo=UTC)
    await service.snooze_conversation("owner", cid, until=until)
    await service.unsnooze_conversation("owner", cid)
    await service.set_retention_exemption("owner", cid, exempt=True)

    policy = await service.get_retention_policy("owner")
    assert policy.months >= 1
    replaced = await service.replace_retention_policy("owner", 3)
    assert replaced.months == 3
    preview = await service.preview_retention("owner")
    assert preview.cutoff is not None

    probe = await service.probe_harness("owner", h.id)
    assert probe.capabilities.kind is HarnessKind.GROK
    models = await service.get_harness_models("owner", h.id)
    modes = await service.get_harness_modes("owner", h.id)
    assert models == probe.capabilities.models
    assert modes == probe.capabilities.modes

    with pytest.raises(DomainError):
        await service.interrupt("owner", cid)


@pytest.mark.asyncio
async def test_start_failure_rolls_back_and_shutdown_timeouts() -> None:
    import asyncio
    import time

    service, _p, publisher = grok_service(_now)

    async def fail_acquire(_worker_id: str) -> None:
        raise RuntimeError("lease unavailable")

    service._coordinator.acquire_and_heartbeat = fail_acquire  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await service.start("worker-fail")
    assert service.started is False
    assert publisher.stopped is True or publisher.started is False

    async def hang() -> None:
        await asyncio.sleep(10)

    async def boom() -> None:
        raise RuntimeError("stop failed")

    deadline = time.monotonic() + 0.05
    await TalkToHarnessesService._run_shutdown_step(hang(), deadline, "hang")
    await TalkToHarnessesService._run_shutdown_step(boom(), deadline + 1, "boom")

    async def cancellable() -> None:
        await asyncio.sleep(10)

    task = asyncio.create_task(cancellable())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await TalkToHarnessesService._run_shutdown_step(task, deadline + 1, "cancel")


@pytest.mark.asyncio
async def test_probe_harness_releases_adapter_after_success_and_failure() -> None:
    service, _p, _pub = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner", name="h", configuration=config)
    released: list[str] = []

    class _ClosableProbe(GrokProbeAdapter):
        async def aclose(self) -> None:
            released.append("ok")

    service._registry.create = lambda kind: _ClosableProbe()  # type: ignore[method-assign, return-value]
    await service.probe_harness("owner", h.id)
    assert released == ["ok"]

    class _ClosableBoom:
        kind = HarnessKind.GROK

        async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
            del config
            raise DomainError(ErrorCode.SANDBOX_UNAVAILABLE, "sandbox down")

        async def aclose(self) -> None:
            released.append("fail")

    service._registry.create = lambda kind: _ClosableBoom()  # type: ignore[method-assign, return-value]
    with pytest.raises(DomainError):
        await service.probe_harness("owner", h.id)
    assert released == ["ok", "fail"]


@pytest.mark.asyncio
async def test_an_unexpected_probe_failure_is_logged_and_sends_the_client_to_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _p, _pub = grok_service(_now)
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    h = await service.create_harness("owner", name="h", configuration=config)
    cause = ValueError("the split's reply has another schema")

    class _UnreadableReply(GrokProbeAdapter):
        async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
            raise cause

    service._registry.create = lambda kind: _UnreadableReply()  # type: ignore[method-assign, return-value]
    with pytest.raises(DomainError) as failure:
        await service.probe_harness("owner", h.id)
    assert failure.value.code is ErrorCode.RUNTIME_START_FAILED
    logged = [record.exc_info for record in caplog.records if str(h.id) in record.getMessage()]
    assert [info and info[1] for info in logged] == [cause]


# ---------------------------------------------------------------------------
# Runtime release: explicit close and delete-closes-runtime
# ---------------------------------------------------------------------------


async def _live_runtime_service(
    tmp_path: Path,
    persistence: MemoryPersistence | None = None,
) -> tuple[TalkToHarnessesService, MemoryPersistence, RuntimeManager, FakeAdapter, Any]:
    """A service whose OPENCODE conversation has a started SDK-managed runtime."""
    persistence = persistence if persistence is not None else MemoryPersistence()
    registry = AdapterRegistry()
    FakeAdapter.instances.clear()
    registry.register(HarnessKind.OPENCODE, FakeAdapter)
    runtime = RuntimeManager(
        persistence,
        registry,
        policy=RuntimePolicy(start_resume_timeout=2.0, graceful_close_timeout=0.3),
        clock=_now,
    )
    service = TalkToHarnessesService(persistence, registry, RecordingPublisher(), _now, runtime)
    config = HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory=str(tmp_path))
    harness = await service.create_harness("owner", name="h", configuration=config)
    cid = (await service.create_conversation("owner", harness.id)).detail.conversation.id
    await runtime.start(conversation_id=cid, owner_id="owner", configuration=config)
    managed = runtime.get_runtime(cid)
    assert managed is not None
    return service, persistence, runtime, FakeAdapter.instances[-1], cid


@pytest.mark.asyncio
async def test_close_runtime_releases_idle_runtime_and_keeps_history(tmp_path: Path) -> None:
    service, persistence, runtime, adapter, cid = await _live_runtime_service(tmp_path)

    await service.close_runtime("owner", cid)

    assert runtime.get_runtime(cid) is None
    assert not runtime._runtimes
    assert adapter.closed is True
    assert "session_closed" in {event.type for event in persistence.events[cid]}
    # The conversation and its native session survive for a later resume.
    snapshot = await service.get_conversation("owner", cid)
    assert snapshot.detail.conversation.id == cid
    state = await persistence.get_snapshot(cid, "owner")
    assert state.binding is not None and state.binding.native_session_id
    # Closing again is a no-op.
    await service.close_runtime("owner", cid)


class _RecordingStopper:
    """Stands in for the sandbox layer's stop; records what it was asked to stop."""

    def __init__(self, result: bool | Exception = True) -> None:
        self.configurations: list[HarnessConfiguration] = []
        self._result = result

    async def __call__(self, configuration: HarnessConfiguration) -> bool:
        self.configurations.append(configuration)
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


@pytest.mark.asyncio
@pytest.mark.parametrize("release_sandbox", [False, True])
async def test_close_runtime_stops_the_sandbox_only_when_asked(
    tmp_path: Path, release_sandbox: bool
) -> None:
    service, persistence, runtime, _adapter, cid = await _live_runtime_service(tmp_path)
    stopper = _RecordingStopper()
    service._stop_sandbox = stopper
    state = await persistence.get_snapshot(cid, "owner")
    assert state.binding is not None

    await service.close_runtime("owner", cid, release_sandbox=release_sandbox)

    assert runtime.get_runtime(cid) is None
    assert stopper.configurations == ([state.binding.configuration] if release_sandbox else [])


@pytest.mark.asyncio
async def test_close_runtime_stops_the_sandbox_after_the_runtime_is_already_gone(
    tmp_path: Path,
) -> None:
    # The idle reap, or an earlier close, released the runtime first; the
    # sandbox is keyed by the binding, so asking for it still stops it.
    service, _persistence, runtime, _adapter, cid = await _live_runtime_service(tmp_path)
    stopper = _RecordingStopper()
    service._stop_sandbox = stopper
    await service.close_runtime("owner", cid)
    assert runtime.get_runtime(cid) is None

    await service.close_runtime("owner", cid, release_sandbox=True)

    assert len(stopper.configurations) == 1


@pytest.mark.asyncio
async def test_close_runtime_survives_a_failed_sandbox_stop(tmp_path: Path) -> None:
    service, _persistence, runtime, _adapter, cid = await _live_runtime_service(tmp_path)
    stopper = _RecordingStopper(RuntimeError("docker unreachable"))
    service._stop_sandbox = stopper

    await service.close_runtime("owner", cid, release_sandbox=True)

    assert runtime.get_runtime(cid) is None
    assert len(stopper.configurations) == 1


def _switch_command(conversation_id: Any, workdir: Path, status: CommandStatus) -> Command:
    return Command(
        conversation_id=conversation_id,
        kind=CommandKind.SWITCH_HARNESS,
        status=status,
        idempotency_key=f"sw-{status.value}",
        payload=SwitchHarnessPayload(
            configuration=HarnessConfiguration(
                kind=HarnessKind.OPENCODE, working_directory=str(workdir)
            )
        ),
        created_at=_now(),
    )


_BusyState = tuple[ConversationState, tuple[ConversationEvent, ...], tuple[Command, ...]]


def _with_active_turn(state: ConversationState, workdir: Path) -> _BusyState:
    del workdir
    running = start_turn(
        submit_turn(state, prompt="go", idempotency_key="s1", now=_now()).state, now=_now()
    )
    return running.state, tuple(running.events), ()


def _with_background_activity(state: ConversationState, workdir: Path) -> _BusyState:
    """BACKGROUND_ACTIVE is busy: the harness is still working after the turn."""
    running, running_events, _commands = _with_active_turn(state, workdir)
    assert running.active_turn is not None
    with_activity = register_activity(
        running, parent_turn_id=running.active_turn.id, now=_now(), title="bg"
    )
    finished = complete_turn(with_activity.state, now=_now())
    assert finished.state.active_turn is None
    assert finished.state.idle_reap_eligible is False
    return finished.state, (*running_events, *with_activity.events, *finished.events), ()


def _with_switch_in_flight(state: ConversationState, workdir: Path) -> _BusyState:
    """An accepted switch replaces the binding; the current runtime stays until it settles."""
    switch = _switch_command(state.conversation.id, workdir, CommandStatus.ACCEPTED)
    pending = state.model_copy(update={"commands": {**state.commands, switch.id: switch}})
    return pending, (), (switch,)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "busy",
    [_with_active_turn, _with_background_activity, _with_switch_in_flight],
    ids=["active-turn", "background-activity", "switch-in-flight"],
)
async def test_close_runtime_refuses_while_the_conversation_is_busy(
    tmp_path: Path, busy: Callable[[ConversationState, Path], _BusyState]
) -> None:
    service, persistence, runtime, adapter, cid = await _live_runtime_service(tmp_path)
    state = await persistence.get_snapshot(cid, "owner")
    busy_state, events, commands = busy(state, tmp_path)
    await persistence.commit_facade_mutation(
        cid, "owner", state.conversation.version, busy_state, events, commands=commands
    )

    with pytest.raises(DomainError) as exc:
        await service.close_runtime("owner", cid)

    assert exc.value.code is ErrorCode.CONVERSATION_BUSY
    assert runtime.get_runtime(cid) is not None
    assert adapter.closed is False


@pytest.mark.asyncio
async def test_close_runtime_rejects_foreign_owner(tmp_path: Path) -> None:
    service, _persistence, runtime, _adapter, cid = await _live_runtime_service(tmp_path)
    with pytest.raises(DomainError):
        await service.close_runtime("intruder", cid)
    assert runtime.get_runtime(cid) is not None


@pytest.mark.asyncio
async def test_soft_delete_closes_live_runtime(tmp_path: Path) -> None:
    service, _persistence, runtime, adapter, cid = await _live_runtime_service(tmp_path)

    await service.soft_delete_conversation("owner", cid)

    assert runtime.get_runtime(cid) is None
    assert not runtime._runtimes
    assert adapter.closed is True
    with pytest.raises(DomainError) as exc:
        await service.get_conversation("owner", cid)
    assert exc.value.code is ErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_soft_delete_refuses_while_switch_is_in_flight(tmp_path: Path) -> None:
    """Delete releases the runtime, so it must not race a switch that replaces it."""
    service, persistence, runtime, adapter, cid = await _live_runtime_service(tmp_path)
    state = await persistence.get_snapshot(cid, "owner")
    switch = _switch_command(cid, tmp_path, CommandStatus.DELIVERED)
    pending = state.model_copy(update={"commands": {**state.commands, switch.id: switch}})
    await persistence.commit_facade_mutation(
        cid, "owner", state.conversation.version, pending, (), commands=(switch,)
    )

    with pytest.raises(DomainError) as exc:
        await service.soft_delete_conversation("owner", cid)

    assert exc.value.code is ErrorCode.CONVERSATION_BUSY
    assert runtime.get_runtime(cid) is not None
    assert adapter.closed is False
    assert "session_closed" not in {event.type for event in persistence.events[cid]}
    snapshot = await service.get_conversation("owner", cid)
    assert snapshot.detail.conversation.deleted_at is None


@pytest.mark.asyncio
async def test_soft_delete_loses_to_turn_queued_after_validation(tmp_path: Path) -> None:
    """A prompt queued between the busy check and the close keeps its runtime."""

    class TurnQueuesAfterSnapshot(MemoryPersistence):
        armed = False

        async def get_snapshot(self, conversation_id: Any, owner_id: str) -> Any:
            stale = await super().get_snapshot(conversation_id, owner_id)
            if self.armed:
                self.armed = False
                queued = submit_turn(stale, prompt="go", idempotency_key="race", now=_now())
                assert queued.command is not None
                await self.commit_facade_mutation(
                    conversation_id,
                    owner_id,
                    stale.conversation.version,
                    queued.state,
                    queued.events,
                    commands=(queued.command,),
                )
            return stale

    store = TurnQueuesAfterSnapshot()
    service, persistence, runtime, adapter, cid = await _live_runtime_service(tmp_path, store)
    store.armed = True

    with pytest.raises(DomainError) as exc:
        await service.soft_delete_conversation("owner", cid)

    assert exc.value.code is ErrorCode.CONVERSATION_BUSY
    assert runtime.get_runtime(cid) is not None
    assert adapter.closed is False
    assert "session_closed" not in {event.type for event in persistence.events[cid]}
    assert persistence.states[cid].queued_turn is not None
    assert persistence.states[cid].conversation.deleted_at is None


@pytest.mark.asyncio
async def test_close_runtime_on_non_owning_worker_refuses(tmp_path: Path) -> None:
    """Runtimes are per worker: a close landing elsewhere must not report success."""
    service_a, persistence, runtime_a, adapter, cid = await _live_runtime_service(tmp_path)
    service_a._worker_id = "worker-a"
    from talktoharnesses.application.persistence import ConversationLease

    persistence.ownership[cid] = ConversationLease("worker-a", 1, _now() + timedelta(minutes=5))
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, FakeAdapter)
    runtime_b = RuntimeManager(persistence, registry, clock=_now)
    service_b = TalkToHarnessesService(persistence, registry, RecordingPublisher(), _now, runtime_b)
    service_b._worker_id = "worker-b"

    with pytest.raises(DomainError) as exc:
        await service_b.close_runtime("owner", cid)

    assert exc.value.code is ErrorCode.CONVERSATION_BUSY
    assert exc.value.details["reason"] == "runtime_owned_by_other_worker"
    assert runtime_a.get_runtime(cid) is not None
    assert adapter.closed is False
    assert "session_closed" not in {event.type for event in persistence.events[cid]}

    # The owning worker closes it; afterwards the other worker's close is a no-op.
    await service_a.close_runtime("owner", cid)
    assert runtime_a.get_runtime(cid) is None
    await service_b.close_runtime("owner", cid)
    await service_a.close_runtime("owner", cid)


@pytest.mark.asyncio
async def test_close_runtime_ignores_expired_lease_of_other_worker(tmp_path: Path) -> None:
    """A dead worker's stale lease holds no runtime; closing is an idempotent no-op."""
    _service_a, persistence, runtime_a, _adapter, cid = await _live_runtime_service(tmp_path)
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, FakeAdapter)
    runtime_b = RuntimeManager(persistence, registry, clock=_now)
    try:
        # worker-a's process row is still live, but its lease has expired.
        assert await persistence.has_live_process(cid)
        from talktoharnesses.application.persistence import ConversationLease

        persistence.ownership[cid] = ConversationLease("worker-a", 1, _now() - timedelta(seconds=1))
        service_b = TalkToHarnessesService(
            persistence, registry, RecordingPublisher(), _now, runtime_b
        )
        service_b._worker_id = "worker-b"

        await service_b.close_runtime("owner", cid)

        assert "session_closed" not in {event.type for event in persistence.events[cid]}
    finally:
        await runtime_b.shutdown()
        await runtime_a.shutdown()


@pytest.mark.asyncio
async def test_switch_validation_accepts_the_default_mode_but_not_an_unadvertised_one() -> None:
    from talktoharnesses.domain import HarnessCapabilities
    from talktoharnesses.domain.models import HarnessModeInfo

    service, p, _pub = grok_service(_now)
    capabilities = HarnessCapabilities(
        kind=HarnessKind.CODEX, version="1", modes=(HarnessModeInfo(id="read_only"),)
    )
    for mode, accepted in (("default", True), ("read_only", True), ("plan", False)):
        config = HarnessConfiguration(kind=HarnessKind.CODEX, working_directory="/ws", mode=mode)
        harness = await service.create_harness("owner", name=mode, configuration=config)
        await p.save_harness_probe(harness.id, "owner", capabilities, probed_at=datetime.now(UTC))
        if accepted:
            await service._validate_switch_target("owner", harness)
        else:
            with pytest.raises(DomainError) as exc:
                await service._validate_switch_target("owner", harness)
            assert (exc.value.details["setting"], exc.value.details["value"]) == ("mode", "plan")


@pytest.mark.asyncio
async def test_switch_validation_matches_a_cursor_selector_by_its_model_id() -> None:
    from talktoharnesses.domain import HarnessCapabilities
    from talktoharnesses.domain.models import HarnessModelInfo

    service, p, _pub = grok_service(_now)
    for kind, model, accepted in (
        (HarnessKind.CURSOR, "composer-2.5[fast=false]", True),
        # Cursor lists its default model as "auto".
        (HarnessKind.CURSOR, "default", True),
        (HarnessKind.CURSOR, "default[]", True),
        (HarnessKind.CURSOR, "composer-3[fast=false]", False),
        # Only Cursor's model ids take parameters.
        (HarnessKind.CODEX, "composer-2.5[fast=false]", False),
    ):
        capabilities = HarnessCapabilities(
            kind=kind,
            version="1",
            models=(HarnessModelInfo(id="auto"), HarnessModelInfo(id="composer-2.5")),
        )
        config = HarnessConfiguration(kind=kind, working_directory="/ws", model=model)
        harness = await service.create_harness("owner", name=model, configuration=config)
        await p.save_harness_probe(harness.id, "owner", capabilities, probed_at=datetime.now(UTC))
        if accepted:
            await service._validate_switch_target("owner", harness)
        else:
            with pytest.raises(DomainError) as exc:
                await service._validate_switch_target("owner", harness)
            # A Cursor selector is refused by its model id, without the parameters.
            refused = "composer-3" if kind is HarnessKind.CURSOR else model
            assert (exc.value.details["setting"], exc.value.details["value"]) == ("model", refused)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "field", "value", "stored"),
    [
        (HarnessKind.GROK, "mode", "", None),
        (HarnessKind.GROK, "mode", "default", "default"),
        (HarnessKind.GROK, "mode", None, None),
        # A client that sends an empty tier for "none" gets the default tier.
        (HarnessKind.CODEX, "service_tier", "", None),
    ],
    ids=["empty-mode", "default-mode", "no-mode", "empty-service-tier"],
)
async def test_create_harness_stores_an_empty_mode_or_tier_as_none(
    kind: HarnessKind, field: str, value: str | None, stored: str | None
) -> None:
    service, p, _pub = grok_service(_now)
    config = HarnessConfiguration.model_validate(
        {"kind": kind, "working_directory": "/ws", field: value}
    )
    harness = await service.create_harness("owner", name=str(value), configuration=config)
    assert getattr(harness.configuration, field) == stored
    assert getattr((await p.get_harness(harness.id, "owner")).configuration, field) == stored


@pytest.mark.asyncio
async def test_service_stop_then_restart_starts_fresh_claim_loop() -> None:
    service, _p, _pub = grok_service(_now)
    await service.start(worker_id="worker-first")
    assert service.processor.claim_loop_healthy is True

    await service.stop()
    assert service.processor.is_running is False
    assert service.processor.is_draining is False

    await service.start(worker_id="worker-second")
    try:
        assert service.processor.is_running is True
        assert service.processor.is_draining is False
        assert service.processor.claim_loop_healthy is True
        assert service.processor._worker_id == "worker-second"
    finally:
        await service.stop()
