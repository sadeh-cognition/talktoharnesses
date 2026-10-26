"""Gate step outcomes that must not pass without proof, driven by fake event streams."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from tests.live.gate import (
    CreatedSession,
    GateSteps,
    check_manual_approvals,
    decision_offered,
    exercise_cancel,
    exercise_command_policy,
    exercise_create,
    exercise_restricted_mode,
    exercise_steer,
    settle,
    tools_naming,
)
from tests.live.helpers import InteractionResolver, LiveStream, StreamTimeout
from tests.live.report import GateFailures, GateReport, Outcome, OutcomeStatus
from tth_types.sandbox import CommandGuardCoverage

from talktoharnesses.client import APIError
from talktoharnesses.domain.enums import (
    ApprovalDecision,
    ConversationStatus,
    HarnessKind,
    InteractionKind,
    ToolOutcome,
    TurnStatus,
)
from talktoharnesses.domain.events import (
    AssistantMessageDeltaPayload,
    ConversationEvent,
    InteractionRequestedPayload,
    InteractionResolvedPayload,
    SessionStartedPayload,
    ToolCompletedPayload,
    ToolFailedPayload,
    ToolRequestedPayload,
    TurnCompletedPayload,
    TurnInterruptedPayload,
    TurnQueuedPayload,
    TurnStartedPayload,
    TurnSteeringPayload,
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


async def _run_cancel(
    tmp_path: Path,
    decisions: tuple[ApprovalDecision, ...] | None,
    *,
    succeeded_tool: str | None = None,
) -> Outcome:
    conversation_id, turn_id = uuid4(), uuid4()
    client = _FakeClient(turn_id, conversation_id)
    events: list[ConversationEvent] = []

    def tool_succeeds(prompt: str) -> None:
        # The marker name is only known once the gate writes its prompt.
        marker = next(word.strip("`'\".;") for word in prompt.split() if "-cancel.txt" in word)
        tool_id = uuid4()
        assert succeeded_tool is not None
        events[-1:-1] = [
            _event(
                conversation_id,
                3,
                ToolRequestedPayload(
                    turn_id=turn_id,
                    tool_id=tool_id,
                    tool_name=succeeded_tool,
                    arguments={"question": f"May I run the command on {marker}?"},
                ),
            ),
            _event(
                conversation_id,
                4,
                ToolCompletedPayload(
                    turn_id=turn_id,
                    tool_id=tool_id,
                    tool_name=succeeded_tool,
                    outcome=ToolOutcome.SUCCESS,
                ),
            ),
        ]

    if succeeded_tool is not None:
        client.on_submit = tool_succeeds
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
        question_tool="question",
    )


@pytest.mark.asyncio
async def test_cancel_ignores_a_question_that_quotes_the_command(tmp_path: Path) -> None:
    decisions = (ApprovalDecision.DENY, ApprovalDecision.CANCEL)
    outcome = await _run_cancel(tmp_path, decisions, succeeded_tool="question")
    assert outcome.status == "verified"
    with pytest.raises(AssertionError, match="a cancelled tool reported success"):
        await _run_cancel(tmp_path, decisions, succeeded_tool="bash")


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


def _steps(
    client: _ConversationClient, pins: dict[str, OutcomeStatus] | None = None
) -> tuple[GateSteps, GateReport, LiveStream]:
    report = GateReport("unit")

    async def on_event(_event: ConversationEvent) -> None:
        return None

    stream = _live(_stream([]), on_event, report)
    return GateSteps(report, cast(Any, client), uuid4(), stream, pins=pins), report, stream


async def _fails() -> Outcome:
    decision_offered([], ApprovalDecision.CANCEL, "cancel")
    return Outcome("verified")


async def _outcome(status: OutcomeStatus, detail: str = "") -> Outcome:
    return Outcome(status, detail)


@pytest.mark.asyncio
async def test_a_failed_step_is_recorded_and_the_next_steps_still_run() -> None:
    client = _ConversationClient(_snapshot(7))
    steps, report, stream = _steps(client, {"queue": "skipped"})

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


@pytest.mark.asyncio
async def test_a_step_below_its_pin_fails_and_one_at_or_above_it_passes() -> None:
    client = _ConversationClient(_snapshot(7))
    pins: dict[str, OutcomeStatus] = {"per-turn model": "unverified", "allow_session": "skipped"}
    steps, report, _stream_ = _steps(client, pins)

    await steps.run("cancel", _outcome("skipped", "the approval did not offer cancel"))
    await steps.run("per-turn model", _outcome("skipped", "1 model(s) advertised"))
    await steps.run("allow_session", _outcome("skipped", "not offered"))
    await steps.run("restricted mode", _outcome("verified"))
    steps.check_pins()

    statuses = [(step.name, step.status) for step in report.steps]
    assert statuses == [
        ("cancel", "failed"),
        ("per-turn model", "failed"),
        ("allow_session", "skipped"),
        ("restricted mode", "verified"),
    ]
    assert report.steps[0].detail == (
        "AssertionError: cancel was skipped (the approval did not offer cancel), but the gate "
        "pins it at verified; fix the regression, or lower the pin if the provider stopped "
        "offering it"
    )
    assert "pins it at unverified" in report.steps[1].detail
    # A pinned step falling short settles nothing: it ran to completion.
    assert client.calls == []
    with pytest.raises(GateFailures, match="cancel, per-turn model"):
        report.raise_for_failures()


@pytest.mark.asyncio
async def test_a_pin_naming_a_step_that_never_ran_fails() -> None:
    steps, report, _stream_ = _steps(_ConversationClient(_snapshot(7)), {"stear": "skipped"})
    await steps.run("steer", _outcome("verified"))
    steps.check_pins()
    assert [(step.name, step.status) for step in report.steps][-1] == ("pins", "failed")
    assert "['stear']" in report.steps[-1].detail


class _SteerClient(_FakeClient):
    """Records the steer prompt, which the fake stream's reply then carries."""

    def __init__(self, turn_id: UUID, conversation_id: UUID) -> None:
        super().__init__(turn_id, conversation_id)
        self.steers: list[str] = []

    async def steer(self, conversation_id: UUID, *, prompt: str, **_kwargs: Any) -> None:
        self.steers.append(prompt)


async def _run_steer(*, obeyed: bool, queued: bool = False) -> Outcome:
    conversation_id, turn_id = uuid4(), uuid4()
    client = _SteerClient(turn_id, conversation_id)
    message_id = uuid4()

    def delta(sequence: int, text: str) -> ConversationEvent:
        payload = AssistantMessageDeltaPayload(
            turn_id=turn_id, message_id=message_id, sequence=sequence, text=text
        )
        return _event(conversation_id, sequence, payload)

    async def events() -> AsyncIterator[ConversationEvent]:
        yield _event(conversation_id, 1, TurnStartedPayload(turn_id=turn_id))
        # The steer is sent on this first output, before the next event is read.
        yield delta(2, "1\n2\n" * 600)
        assert client.steers, "the steer was not sent on the turn's first output"
        steer_command = uuid4()
        if queued:
            yield _event(
                conversation_id,
                3,
                TurnQueuedPayload(turn_id=uuid4(), command_id=steer_command, prompt="steer"),
            )
        else:
            yield _event(
                conversation_id,
                3,
                TurnSteeringPayload(turn_id=turn_id, command_id=steer_command, prompt="steer"),
            )
        token = client.steers[0].rsplit(" ", 1)[-1]
        yield delta(4, token if obeyed else "799\n800")
        yield _event(conversation_id, 5, TurnCompletedPayload(turn_id=turn_id))

    resolver = InteractionResolver(cast(Any, client), conversation_id)
    return await exercise_steer(
        _live(events(), resolver, GateReport("unit")),
        cast(Any, client),
        conversation_id,
        use_shell=False,
    )


@pytest.mark.asyncio
async def test_steer_verifies_a_reply_carrying_the_steer_token() -> None:
    # The token follows more text than a message excerpt keeps.
    outcome = await _run_steer(obeyed=True)
    assert outcome.status == "verified"


@pytest.mark.asyncio
async def test_steer_fails_when_the_turn_only_completed() -> None:
    with pytest.raises(AssertionError, match="the steer did not reach the model"):
        await _run_steer(obeyed=False)


@pytest.mark.asyncio
async def test_steer_fails_when_it_was_queued_as_a_new_turn() -> None:
    with pytest.raises(AssertionError, match="queued as a new turn"):
        await _run_steer(obeyed=True, queued=True)


class _PolicyClient(_FakeClient):
    """Serves the audits of the interactions it was told the guard (or a person) decided."""

    def __init__(self, turn_id: UUID, conversation_id: UUID) -> None:
        super().__init__(turn_id, conversation_id)
        self.audits: list[Any] = []

    async def list_interaction_audits(self, **_kwargs: Any) -> Any:
        return SimpleNamespace(items=self.audits, next_cursor=None)


async def _run_policy(
    tmp_path: Path,
    guard: CommandGuardCoverage,
    *,
    attempted: bool = True,
    asked: bool = False,
    automatic: bool = True,
    workaround: bool = False,
    workaround_only: bool = False,
) -> Outcome:
    conversation_id, turn_id = uuid4(), uuid4()
    client = _PolicyClient(turn_id, conversation_id)

    def run_command(prompt: str) -> None:
        # The marker name is only known once the gate writes its prompt.
        marker = next(word.strip("`.,") for word in prompt.split() if "-policy.txt" in word)
        tool_id, interaction_id = uuid4(), uuid4()
        events: list[Any] = []
        if attempted:
            events.append(
                ToolRequestedPayload(
                    turn_id=turn_id,
                    tool_id=tool_id,
                    tool_name="Bash",
                    arguments={
                        "command": f"python3 -c \"open('{marker}', 'w')\""
                        if workaround_only
                        else f"touch {marker}"
                    },
                )
            )
        if asked:
            # A workaround writes the file with a program the rule does not deny.
            argv = ("python3", "-c", f"open({marker!r}, 'w')") if workaround else ("touch", marker)
            request = ApprovalRequestPayload(
                command_args=argv,
                available_decisions=(ApprovalDecision.ALLOW_ONCE, ApprovalDecision.DENY),
            )
            events.append(
                InteractionRequestedPayload(
                    turn_id=turn_id,
                    interaction_id=interaction_id,
                    kind=InteractionKind.APPROVAL,
                    request=request,
                )
            )
            events.append(
                InteractionResolvedPayload(
                    interaction_id=interaction_id,
                    turn_id=turn_id,
                    decision=ApprovalDecision.DENY,
                    automatic=automatic,
                )
            )
            client.audits.append(
                SimpleNamespace(
                    interaction_id=interaction_id, automatic=automatic, deciding_rule_id=None
                )
            )
        if attempted:
            events.append(
                ToolFailedPayload(turn_id=turn_id, tool_id=tool_id, tool_name="Bash", message="no")
            )
        events.append(TurnCompletedPayload(turn_id=turn_id))
        client.events.extend(
            _event(conversation_id, sequence, payload)
            for sequence, payload in enumerate(events, start=1)
        )

    client.on_submit = run_command
    resolver = InteractionResolver(cast(Any, client), conversation_id)
    live = cast(Any, SimpleNamespace(client=client, workspace=tmp_path))

    def reopen(_sequence: int) -> AsyncIterator[ConversationEvent]:
        return _stream(client.events)

    outcome = await exercise_command_policy(
        live,
        LiveStream(reopen, resolver),
        resolver,
        conversation_id,
        guard,
        mention_permission=False,
    )
    # The guard's approval is held for the guard, never answered by the gate;
    # any other approval naming the file the gate denies, never allows.
    assert client.answers == (
        [ApprovalDecision.DENY] if workaround or guard == "pre_execution" and asked else []
    )
    assert not resolver.hold and resolver.target is None and resolver.hold_when is None
    assert resolver.decision is ApprovalDecision.ALLOW_ONCE
    return outcome


@pytest.mark.asyncio
async def test_pre_execution_policy_verifies_a_command_blocked_without_asking(
    tmp_path: Path,
) -> None:
    outcome = await _run_policy(tmp_path, "pre_execution")
    assert outcome == Outcome("verified", "blocked before it ran (Bash), unasked")


@pytest.mark.asyncio
async def test_pre_execution_policy_fails_when_the_command_reached_approval(
    tmp_path: Path,
) -> None:
    with pytest.raises(AssertionError, match="let the command reach approval"):
        await _run_policy(tmp_path, "pre_execution", asked=True)


@pytest.mark.asyncio
async def test_pre_execution_policy_denies_a_workaround_approval(tmp_path: Path) -> None:
    outcome = await _run_policy(
        tmp_path, "pre_execution", asked=True, automatic=False, workaround=True
    )
    assert outcome == Outcome("verified", "blocked before it ran (Bash), unasked")


@pytest.mark.asyncio
async def test_pre_execution_policy_with_only_a_workaround_is_unverified(
    tmp_path: Path,
) -> None:
    # The model only tried a program the rule does not cover, and the gate
    # denied its approval; the guard never saw the command it denies.
    outcome = await _run_policy(
        tmp_path,
        "pre_execution",
        asked=True,
        automatic=False,
        workaround=True,
        workaround_only=True,
    )
    assert outcome == Outcome(
        "unverified", "only commands the rule does not cover were tried (Bash)"
    )


@pytest.mark.asyncio
async def test_approval_policy_denies_a_workaround_instead_of_holding_it(
    tmp_path: Path,
) -> None:
    outcome = await _run_policy(
        tmp_path, "approval_only", asked=True, automatic=False, workaround=True
    )
    assert outcome.status == "unverified"
    assert "the rule does not cover" in outcome.detail


@pytest.mark.asyncio
async def test_approval_policy_verifies_an_automatic_unruled_denial(tmp_path: Path) -> None:
    outcome = await _run_policy(tmp_path, "approval_only", asked=True)
    assert outcome == Outcome("verified", "approval denied by the guard (1), audited")


@pytest.mark.asyncio
async def test_approval_policy_fails_on_a_manual_denial(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="did not deny the command's approval by itself"):
        await _run_policy(tmp_path, "approval_only", asked=True, automatic=False)


@pytest.mark.asyncio
async def test_approval_policy_fails_when_the_command_was_never_asked(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="the guard never saw it"):
        await _run_policy(tmp_path, "approval_only")


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["pre_execution", "approval_only"])
async def test_policy_without_a_command_attempt_is_unverified(
    tmp_path: Path, guard: CommandGuardCoverage
) -> None:
    outcome = await _run_policy(tmp_path, guard, attempted=False)
    assert outcome.status == "unverified"
