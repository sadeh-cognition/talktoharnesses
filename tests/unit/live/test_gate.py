"""Gate step outcomes that must not pass without proof, driven by fake event streams."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from tests.live.gate import (
    decision_offered,
    exercise_cancel,
    exercise_restricted_mode,
    tools_naming,
)
from tests.live.helpers import InteractionResolver, LiveStream
from tests.live.report import GateReport

from talktoharnesses.domain.enums import ApprovalDecision, HarnessKind, InteractionKind
from talktoharnesses.domain.events import (
    ConversationEvent,
    InteractionRequestedPayload,
    SessionStartedPayload,
    ToolRequestedPayload,
    TurnCompletedPayload,
    TurnInterruptedPayload,
)
from talktoharnesses.domain.models import ApprovalRequestPayload, HarnessConfiguration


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


def _request(*decisions: ApprovalDecision) -> ApprovalRequestPayload:
    return ApprovalRequestPayload(available_decisions=decisions)


class _FakeClient:
    """Submits one known turn and records interaction answers."""

    def __init__(self, turn_id: UUID, conversation_id: UUID) -> None:
        self.turn_id = turn_id
        self.conversation_id = conversation_id
        self.events: list[ConversationEvent] = []
        self.answers: list[Any] = []
        self.on_submit: Callable[[str], None] = lambda _prompt: None

    async def submit_turn(self, conversation_id: UUID, *, prompt: str, **_kwargs: Any) -> Any:
        self.on_submit(prompt)
        return SimpleNamespace(turn=SimpleNamespace(id=self.turn_id))

    async def resolve_interaction(
        self, conversation_id: UUID, interaction_id: UUID, **kwargs: Any
    ) -> None:
        self.answers.append(kwargs.get("decision"))

    async def create_harness(self, **_kwargs: Any) -> Any:
        return SimpleNamespace(id=uuid4())

    async def probe_harness(self, harness_id: UUID, **_kwargs: Any) -> None:
        return None

    async def create_conversation(self, harness_id: UUID, **_kwargs: Any) -> Any:
        conversation = SimpleNamespace(id=self.conversation_id)
        return SimpleNamespace(detail=SimpleNamespace(conversation=conversation))

    def stream_conversation_events(self, conversation_id: UUID) -> Any:
        return _stream(self.events)


def test_decision_offered_requires_an_approval() -> None:
    with pytest.raises(AssertionError, match="raised no approval"):
        decision_offered([], ApprovalDecision.CANCEL, "cancel")
    assert not decision_offered([_request(ApprovalDecision.DENY)], ApprovalDecision.CANCEL, "x")
    assert decision_offered(
        [_request(ApprovalDecision.DENY), _request(ApprovalDecision.CANCEL)],
        ApprovalDecision.CANCEL,
        "x",
    )


def test_tools_naming_finds_only_calls_that_name_the_file() -> None:
    conversation_id, turn_id = uuid4(), uuid4()
    named, other = uuid4(), uuid4()
    events = [
        _event(
            conversation_id,
            1,
            ToolRequestedPayload(
                turn_id=turn_id, tool_id=named, tool_name="Write", arguments={"path": "a/m.txt"}
            ),
        ),
        _event(
            conversation_id,
            2,
            ToolRequestedPayload(
                turn_id=turn_id, tool_id=other, tool_name="Read", arguments={"path": "b.txt"}
            ),
        ),
    ]
    assert tools_naming(events, "m.txt") == {named: "Write"}


async def _run_cancel(tmp_path: Path, decisions: tuple[ApprovalDecision, ...] | None) -> GateReport:
    conversation_id, turn_id = uuid4(), uuid4()
    client = _FakeClient(turn_id, conversation_id)
    events: list[ConversationEvent] = []
    if decisions is not None:
        request = InteractionRequestedPayload(
            turn_id=turn_id,
            interaction_id=uuid4(),
            kind=InteractionKind.APPROVAL,
            request=_request(*decisions),
        )
        events.append(_event(conversation_id, 1, request))
    events.append(_event(conversation_id, 2, TurnInterruptedPayload(turn_id=turn_id)))
    resolver = InteractionResolver(cast(Any, client), conversation_id)
    report = GateReport("unit")
    live = cast(Any, SimpleNamespace(client=client, workspace=tmp_path))
    await exercise_cancel(
        live,
        LiveStream(_stream(events), resolver),
        resolver,
        conversation_id,
        mention_permission=False,
        report=report,
    )
    return report


@pytest.mark.asyncio
async def test_cancel_fails_when_the_turn_raised_no_approval(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="raised no approval"):
        await _run_cancel(tmp_path, None)


@pytest.mark.asyncio
async def test_cancel_skips_only_when_cancel_is_not_offered(tmp_path: Path) -> None:
    report = await _run_cancel(tmp_path, (ApprovalDecision.ALLOW_ONCE, ApprovalDecision.DENY))
    assert [(step.name, step.status) for step in report.steps] == [("cancel", "skipped")]


@pytest.mark.asyncio
async def test_cancel_verifies_an_offered_cancel(tmp_path: Path) -> None:
    report = await _run_cancel(tmp_path, (ApprovalDecision.DENY, ApprovalDecision.CANCEL))
    assert [(step.name, step.status) for step in report.steps] == [("cancel", "verified")]


async def _run_restricted(tmp_path: Path, *, attempted: bool) -> GateReport:
    conversation_id, turn_id = uuid4(), uuid4()
    client = _FakeClient(turn_id, conversation_id)

    def attempt_write(prompt: str) -> None:
        # The marker name is only known once the gate writes its prompt.
        marker = next(word.strip("`") for word in prompt.split() if "-mode.txt" in word)
        tool = ToolRequestedPayload(
            turn_id=turn_id, tool_id=uuid4(), tool_name="Write", arguments={"path": marker}
        )
        client.events.insert(1, _event(conversation_id, 2, tool))

    if attempted:
        client.on_submit = attempt_write
    started = SessionStartedPayload(
        binding_id=uuid4(), harness_kind=HarnessKind.CLAUDE, mode="plan"
    )
    client.events.extend(
        [
            _event(conversation_id, 1, started),
            _event(conversation_id, 3, TurnCompletedPayload(turn_id=turn_id)),
        ]
    )
    report = GateReport("unit")
    live = cast(Any, SimpleNamespace(client=client, workspace=tmp_path))
    configuration = HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory=str(tmp_path))
    await exercise_restricted_mode(live, configuration, "plan", "edit", report)
    return report


@pytest.mark.asyncio
async def test_restricted_mode_without_a_write_attempt_is_unverified(tmp_path: Path) -> None:
    report = await _run_restricted(tmp_path, attempted=False)
    [step] = report.steps
    assert step.status == "unverified" and "no tool call named the file" in step.detail


@pytest.mark.asyncio
async def test_restricted_mode_verifies_a_blocked_write_attempt(tmp_path: Path) -> None:
    report = await _run_restricted(tmp_path, attempted=True)
    [step] = report.steps
    assert step.status == "verified"
    assert step.detail == "plan mode blocked the attempted edit write (Write) without asking"
