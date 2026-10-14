"""Gate step outcomes that must not pass without proof, driven by fake event streams."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast
from uuid import UUID, uuid4

import httpx
import pytest
from tests.live.gate import (
    CreatedSession,
    GateSteps,
    check_manual_approvals,
    decision_offered,
    exercise_cancel,
    exercise_create,
    exercise_restricted_mode,
    settle,
    tools_naming,
)
from tests.live.helpers import InteractionResolver, LiveStream, StreamTimeout
from tests.live.report import GateFailures, GateReport, Outcome

from talktoharnesses.client import APIError
from talktoharnesses.domain.enums import (
    ApprovalDecision,
    ConversationStatus,
    HarnessKind,
    InteractionKind,
    TurnStatus,
)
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


def _live(
    items: AsyncIterator[ConversationEvent],
    on_event: Callable[[ConversationEvent], Awaitable[None]],
    report: GateReport | None = None,
) -> LiveStream:
    """A stream over ``items``; a reopen reads on from where they stopped."""
    return LiveStream(lambda _sequence: items, on_event, report)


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

    def stream_conversation_events(self, conversation_id: UUID, *, after_sequence: int = 0) -> Any:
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


async def _run_cancel(tmp_path: Path, decisions: tuple[ApprovalDecision, ...] | None) -> Outcome:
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
    live = cast(Any, SimpleNamespace(client=client, workspace=tmp_path))
    return await exercise_cancel(
        live,
        _live(_stream(events), resolver),
        resolver,
        conversation_id,
        mention_permission=False,
    )


@pytest.mark.asyncio
async def test_cancel_fails_when_the_turn_raised_no_approval(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="raised no approval"):
        await _run_cancel(tmp_path, None)


@pytest.mark.asyncio
async def test_cancel_skips_only_when_cancel_is_not_offered(tmp_path: Path) -> None:
    outcome = await _run_cancel(tmp_path, (ApprovalDecision.ALLOW_ONCE, ApprovalDecision.DENY))
    assert outcome.status == "skipped"


@pytest.mark.asyncio
async def test_cancel_verifies_an_offered_cancel(tmp_path: Path) -> None:
    outcome = await _run_cancel(tmp_path, (ApprovalDecision.DENY, ApprovalDecision.CANCEL))
    assert outcome == Outcome("verified", "command blocked; turn interrupted")


async def _run_restricted(tmp_path: Path, *, attempted: bool) -> Outcome:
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
    live = cast(Any, SimpleNamespace(client=client, workspace=tmp_path))
    configuration = HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory=str(tmp_path))
    return await exercise_restricted_mode(live, configuration, "plan", "edit", GateReport("unit"))


@pytest.mark.asyncio
async def test_restricted_mode_without_a_write_attempt_is_unverified(tmp_path: Path) -> None:
    step = await _run_restricted(tmp_path, attempted=False)
    assert step.status == "unverified" and "no tool call named the file" in step.detail


@pytest.mark.asyncio
async def test_restricted_mode_verifies_a_blocked_write_attempt(tmp_path: Path) -> None:
    step = await _run_restricted(tmp_path, attempted=True)
    assert step.status == "verified"
    assert step.detail == "plan mode blocked the attempted edit write (Write) without asking"


def _snapshot(
    sequence: int,
    *,
    active: UUID | None = None,
    queued: bool = False,
    status: ConversationStatus = ConversationStatus.IDLE,
) -> Any:
    turns = (SimpleNamespace(status=TurnStatus.QUEUED),) if queued else ()
    conversation = SimpleNamespace(active_turn_id=active, status=status)
    return SimpleNamespace(
        sequence=sequence, detail=SimpleNamespace(conversation=conversation, turns=turns)
    )


class _ConversationClient:
    """Serves conversation snapshots in order (the last repeats) and records settle calls."""

    def __init__(self, *snapshots: Any) -> None:
        self.snapshots = list(snapshots)
        self.calls: list[str] = []

    async def get_conversation(self, conversation_id: UUID) -> Any:
        self.calls.append("get")
        item = self.snapshots.pop(0) if len(self.snapshots) > 1 else self.snapshots[0]
        if isinstance(item, Exception):
            raise item
        return item

    async def interrupt(self, conversation_id: UUID) -> None:
        self.calls.append("interrupt")

    async def cancel_queued_prompt(self, conversation_id: UUID) -> None:
        self.calls.append("cancel_queued")


def _steps(client: _ConversationClient) -> tuple[GateSteps, GateReport, LiveStream]:
    report = GateReport("unit")

    async def on_event(_event: ConversationEvent) -> None:
        return None

    stream = _live(_stream([]), on_event, report)
    return GateSteps(report, cast(Any, client), uuid4(), stream), report, stream


async def _fails() -> Outcome:
    decision_offered([], ApprovalDecision.CANCEL, "cancel")
    return Outcome("verified")


async def _outcome(status: Literal["verified", "skipped"], detail: str = "") -> Outcome:
    return Outcome(status, detail)


@pytest.mark.asyncio
async def test_a_failed_step_is_recorded_and_the_next_steps_still_run() -> None:
    client = _ConversationClient(_snapshot(7))
    steps, report, stream = _steps(client)

    await steps.run("cancel", _fails())
    await steps.run("mcp", _outcome("verified"))
    await steps.run("queue", _outcome("skipped", "prompts sent mid-turn steer"))
    await steps.run("structured question", _outcome("verified", "AskUserQuestion"))

    statuses = [(step.name, step.status, step.detail) for step in report.steps]
    assert statuses[1:] == [
        ("mcp", "verified", ""),
        ("queue", "skipped", "prompts sent mid-turn steer"),
        ("structured question", "verified", "AskUserQuestion"),
    ]
    name, status, detail = statuses[0]
    assert (name, status) == ("cancel", "failed")
    # The detail names the live-test line that raised.
    assert detail.startswith("gate.py:") and "AssertionError: the cancel turn raised no" in detail
    # The idle conversation needed no interrupt; the stream reads on after its sequence.
    assert client.calls == ["get"]
    assert stream.sequence == 7
    with pytest.raises(GateFailures, match="live gate steps failed: cancel"):
        report.raise_for_failures()


@pytest.mark.asyncio
async def test_a_failure_outside_the_gate_conversation_settles_nothing() -> None:
    client = _ConversationClient(_snapshot(7))
    steps, report, stream = _steps(client)
    await steps.run("allow_session", _fails(), uses="sandbox")
    assert [step.status for step in report.steps] == ["failed"]
    assert client.calls == [] and stream.sequence == 0


@pytest.mark.asyncio
async def test_steps_that_run_turns_are_not_run_on_an_unsettled_conversation() -> None:
    client = _ConversationClient(RuntimeError("proxy unreachable"))
    steps, report, stream = _steps(client)
    ran: list[str] = []

    async def step(name: str) -> Outcome:
        ran.append(name)
        return Outcome("verified")

    await steps.run("cold resume", _fails())
    await steps.run("mcp", step("mcp"))
    await steps.run("effort", step("effort"), uses="sandbox")
    await steps.run("rules", step("rules"), uses="nothing")

    assert ran == ["rules"]
    assert [(step.name, step.status) for step in report.steps] == [
        ("cold resume", "failed"),
        ("mcp", "skipped"),
        ("effort", "skipped"),
        ("rules", "verified"),
    ]
    skipped = report.steps[1].detail
    assert skipped.startswith("not run: the conversation did not settle after cold resume failed")
    assert skipped.endswith("RuntimeError: proxy unreachable)")
    assert stream.sequence == 0
    # The settle failure is raised with the step failures, traceback and all.
    with pytest.raises(GateFailures) as raised:
        report.raise_for_failures()
    unsettled = raised.value.exceptions[1]
    assert isinstance(unsettled, RuntimeError)
    assert unsettled.__notes__ == ["live gate: settling after cold resume failed"]


@pytest.mark.asyncio
async def test_steps_that_time_out_in_a_row_stop_the_turns_after_them() -> None:
    client = _ConversationClient(_snapshot(7))
    steps, report, stream = _steps(client)
    ran: list[str] = []

    async def times_out() -> Outcome:
        raise TimeoutError

    async def step(name: str) -> Outcome:
        ran.append(name)
        return Outcome("verified")

    await steps.run("cancel", times_out())
    await steps.run("mcp", step("mcp"))
    await steps.run("deny", times_out())
    await steps.run("steer", times_out())
    await steps.run("effort", step("effort"), uses="sandbox")
    await steps.run("rules", step("rules"), uses="nothing")

    # A step that passes between timeouts resets the count.
    assert ran == ["mcp", "rules"]
    statuses = [(step.name, step.status) for step in report.steps]
    assert statuses == [
        ("cancel", "failed"),
        ("mcp", "verified"),
        ("deny", "failed"),
        ("steer", "failed"),
        ("effort", "skipped"),
        ("rules", "verified"),
    ]
    assert report.steps[4].detail == (
        "not run: 2 steps in a row timed out, up to steer; the provider looks stalled"
    )
    # The stalled step's conversation is not settled: nothing runs in it again.
    assert client.calls == ["get", "get"] and stream.sequence == 7


@pytest.mark.asyncio
async def test_settle_retries_transient_failures() -> None:
    client = _ConversationClient(
        APIError(503, "database_busy", "database is locked"),
        httpx.ReadTimeout("read timed out"),
        _snapshot(6),
    )
    assert await settle(cast(Any, client), uuid4(), poll=0) == 6
    assert client.calls == ["get", "get", "get"]


@pytest.mark.asyncio
async def test_settle_cancels_queued_prompts_and_interrupts_the_turn_once() -> None:
    turn_id = uuid4()
    client = _ConversationClient(
        _snapshot(3, active=turn_id, queued=True, status=ConversationStatus.RUNNING),
        _snapshot(4, active=turn_id, status=ConversationStatus.RUNNING),
        _snapshot(5, status=ConversationStatus.RUNNING),
        _snapshot(6),
    )
    assert await settle(cast(Any, client), uuid4(), poll=0) == 6
    assert client.calls == ["get", "cancel_queued", "interrupt", "get", "get", "get"]


@pytest.mark.asyncio
async def test_settle_gives_up_on_a_turn_that_never_ends() -> None:
    client = _ConversationClient(_snapshot(3, active=uuid4(), status=ConversationStatus.RUNNING))
    with pytest.raises(TimeoutError):
        await settle(cast(Any, client), uuid4(), timeout=0.05, poll=0.01)
    assert client.calls.count("interrupt") == 1


@pytest.mark.asyncio
async def test_create_keeps_its_session_when_its_checks_fail() -> None:
    conversation_id, turn_id = uuid4(), uuid4()
    client = _FakeClient(turn_id, conversation_id)
    started = SessionStartedPayload(
        binding_id=uuid4(), native_session_id="native-1", harness_kind=HarnessKind.CURSOR
    )
    events = [
        _event(conversation_id, 1, started),
        _event(conversation_id, 2, TurnCompletedPayload(turn_id=turn_id)),
    ]
    resolver = InteractionResolver(cast(Any, client), conversation_id)
    created = CreatedSession()
    with pytest.raises(AssertionError, match="0 interactions"):
        await exercise_create(
            _live(_stream(events), resolver, GateReport("unit")),
            cast(Any, client),
            conversation_id,
            "create-turn token=0123456789ab",
            min_interactions=1,
            created=created,
        )
    assert (created.turn_id, created.native_id) == (turn_id, "native-1")


@pytest.mark.asyncio
async def test_create_keeps_its_session_when_its_turn_times_out() -> None:
    conversation_id, turn_id = uuid4(), uuid4()
    client = _FakeClient(turn_id, conversation_id)
    started = SessionStartedPayload(
        binding_id=uuid4(), native_session_id="native-1", harness_kind=HarnessKind.CURSOR
    )
    read = [_event(conversation_id, 1, started)]

    class _TimesOut(LiveStream):
        async def wait_until(self, predicate: Any, *, timeout: float = 180.0) -> Any:
            raise StreamTimeout(timeout, read)

    resolver = InteractionResolver(cast(Any, client), conversation_id)
    created = CreatedSession()
    with pytest.raises(StreamTimeout, match=r"read \['session_started'\]"):
        await exercise_create(
            _TimesOut(lambda _sequence: _stream([]), resolver, GateReport("unit")),
            cast(Any, client),
            conversation_id,
            "create-turn token=0123456789ab",
            min_interactions=1,
            created=created,
        )
    assert (created.turn_id, created.native_id) == (turn_id, "native-1")


@pytest.mark.asyncio
async def test_manual_approvals_are_not_checked_when_no_step_raised_one() -> None:
    resolver = InteractionResolver(cast(Any, None), uuid4())
    report = GateReport("unit")
    report.failed("deny", AssertionError("the deny turn raised no approval"))
    outcome = await check_manual_approvals(resolver, report)
    assert outcome.status == "skipped"
    assert outcome.detail.startswith("not run: no approval was raised")
    # Without an earlier failure, no approvals at all fails the check.
    with pytest.raises(AssertionError, match="approvals carried actions"):
        await check_manual_approvals(resolver, GateReport("unit"))
