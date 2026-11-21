"""Gate step outcomes that must not pass without proof, driven by fake event streams."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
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
    exercise_permissive_mode,
    exercise_restricted_mode,
    exercise_steer,
    exercise_structured_question,
    settle,
    tools_naming,
)
from tests.live.helpers import InteractionResolver, LiveStream, StreamTimeout
from tests.live.report import GateFailures, GateReport, Outcome, OutcomeStatus
from tests.unit.live.fake_streams import live_stream, make_event, replay
from tth_types.sandbox import CommandGuardCoverage

from talktoharnesses.client import APIError
from talktoharnesses.domain.enums import (
    ApprovalDecision,
    ConversationStatus,
    ErrorCode,
    HarnessKind,
    InteractionKind,
    ToolOutcome,
    TurnStatus,
)
from talktoharnesses.domain.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    ConversationEvent,
    InteractionRequestedPayload,
    InteractionResolvedPayload,
    SessionStartedPayload,
    ToolCompletedPayload,
    ToolFailedPayload,
    ToolRequestedPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnInterruptedPayload,
    TurnQueuedPayload,
    TurnStartedPayload,
    TurnSteeringPayload,
    UsageUpdatedPayload,
)
from talktoharnesses.domain.models import (
    ApprovalRequestPayload,
    CanonicalQuestion,
    CanonicalQuestionOption,
    HarnessConfiguration,
    StructuredQuestionPayload,
)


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
        return replay(self.events)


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
        make_event(
            conversation_id,
            1,
            ToolRequestedPayload(
                turn_id=turn_id, tool_id=named, tool_name="Write", arguments={"path": "a/m.txt"}
            ),
        ),
        make_event(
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
            make_event(
                conversation_id,
                3,
                ToolRequestedPayload(
                    turn_id=turn_id,
                    tool_id=tool_id,
                    tool_name=succeeded_tool,
                    arguments={"question": f"May I run the command on {marker}?"},
                ),
            ),
            make_event(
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
        events.append(make_event(conversation_id, 1, request))
    events.append(make_event(conversation_id, 2, TurnInterruptedPayload(turn_id=turn_id)))
    resolver = InteractionResolver(cast(Any, client), conversation_id)
    live = cast(Any, SimpleNamespace(client=client, workspace=tmp_path))
    return await exercise_cancel(
        live,
        live_stream(replay(events), resolver),
        resolver,
        conversation_id,
        mention_permission=False,
        question_tool="question",
    )


_CANCEL_OFFERED = (ApprovalDecision.DENY, ApprovalDecision.CANCEL)
_CANCEL_VERIFIED = Outcome("verified", "command blocked; turn interrupted")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decisions", "succeeded_tool", "expected"),
    [
        pytest.param(_CANCEL_OFFERED, None, _CANCEL_VERIFIED, id="verifies-an-offered-cancel"),
        pytest.param(
            _CANCEL_OFFERED,
            "question",
            _CANCEL_VERIFIED,
            id="ignores-a-question-that-quotes-the-command",
        ),
        pytest.param(
            (ApprovalDecision.ALLOW_ONCE, ApprovalDecision.DENY),
            None,
            Outcome(
                "skipped", "the approval did not offer cancel; offered [['allow_once', 'deny']]"
            ),
            id="skips-only-when-cancel-is-not-offered",
        ),
    ],
)
async def test_cancel_outcomes(
    tmp_path: Path,
    decisions: tuple[ApprovalDecision, ...],
    succeeded_tool: str | None,
    expected: Outcome,
) -> None:
    assert await _run_cancel(tmp_path, decisions, succeeded_tool=succeeded_tool) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decisions", "succeeded_tool", "message"),
    [
        pytest.param(
            _CANCEL_OFFERED,
            "bash",
            "a cancelled tool reported success",
            id="fails-when-a-cancelled-tool-reported-success",
        ),
        pytest.param(None, None, "raised no approval", id="fails-without-an-approval"),
    ],
)
async def test_cancel_failures(
    tmp_path: Path,
    decisions: tuple[ApprovalDecision, ...] | None,
    succeeded_tool: str | None,
    message: str,
) -> None:
    with pytest.raises(AssertionError, match=message):
        await _run_cancel(tmp_path, decisions, succeeded_tool=succeeded_tool)


async def _run_restricted(tmp_path: Path, *, attempted: bool) -> Outcome:
    conversation_id, turn_id = uuid4(), uuid4()
    client = _FakeClient(turn_id, conversation_id)

    def attempt_write(prompt: str) -> None:
        # The marker name is only known once the gate writes its prompt.
        marker = next(word.strip("`") for word in prompt.split() if "-mode.txt" in word)
        tool = ToolRequestedPayload(
            turn_id=turn_id, tool_id=uuid4(), tool_name="Write", arguments={"path": marker}
        )
        client.events.insert(1, make_event(conversation_id, 2, tool))

    if attempted:
        client.on_submit = attempt_write
    started = SessionStartedPayload(
        binding_id=uuid4(), harness_kind=HarnessKind.CLAUDE, mode="plan"
    )
    client.events.extend(
        [
            make_event(conversation_id, 1, started),
            make_event(conversation_id, 3, TurnCompletedPayload(turn_id=turn_id)),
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


async def _run_permissive(
    tmp_path: Path,
    *,
    writes: bool = True,
    asked: bool = False,
    failed: bool = False,
) -> Outcome:
    conversation_id, turn_id = uuid4(), uuid4()
    client = _FakeClient(turn_id, conversation_id)

    def on_submit(prompt: str) -> None:
        marker = next(word.strip("`") for word in prompt.split() if "-permissive.txt" in word)
        if writes:
            (tmp_path / marker).write_text("ok")
        if asked:
            approval = InteractionRequestedPayload(
                turn_id=turn_id,
                interaction_id=uuid4(),
                kind=InteractionKind.APPROVAL,
                request=ApprovalRequestPayload(
                    path=marker,
                    available_decisions=(ApprovalDecision.ALLOW_ONCE, ApprovalDecision.DENY),
                ),
            )
            client.events.insert(1, make_event(conversation_id, 2, approval))

    client.on_submit = on_submit
    started = SessionStartedPayload(
        binding_id=uuid4(), harness_kind=HarnessKind.ANTIGRAVITY, mode="accept-edits"
    )
    usage = UsageUpdatedPayload(turn_id=turn_id, input_tokens=10, output_tokens=5, total_tokens=15)
    terminal = (
        TurnFailedPayload(turn_id=turn_id, error_code=ErrorCode.PROTOCOL_ERROR, message="boom")
        if failed
        else TurnCompletedPayload(turn_id=turn_id)
    )
    client.events.extend(
        [
            make_event(conversation_id, 1, started),
            make_event(conversation_id, 3, usage),
            make_event(conversation_id, 4, terminal),
        ]
    )
    live = cast(Any, SimpleNamespace(client=client, workspace=tmp_path))
    configuration = HarnessConfiguration(
        kind=HarnessKind.ANTIGRAVITY, working_directory=str(tmp_path)
    )
    return await exercise_permissive_mode(live, configuration, "accept-edits", GateReport("unit"))


@pytest.mark.asyncio
async def test_permissive_mode_verifies_an_unasked_write(tmp_path: Path) -> None:
    step = await _run_permissive(tmp_path)
    assert step == Outcome("verified", "accept-edits mode wrote the file without asking")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "message"),
    [
        pytest.param({"asked": True}, "asked before writing", id="fails-when-it-asked"),
        pytest.param({"writes": False}, "did not let the write through", id="fails-without-write"),
        pytest.param({"failed": True}, "ended with turn_failed", id="fails-on-failed-turn"),
    ],
)
async def test_permissive_mode_failures(
    tmp_path: Path, options: dict[str, bool], message: str
) -> None:
    with pytest.raises(AssertionError, match=message):
        await _run_permissive(tmp_path, **options)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "reply", "passes"),
    [
        ("(Recommended) Red", "Red", True),
        ("(Recommended) Red", "(Recommended) Red", True),
        ("(Recommended)", "unrelated reply", False),
    ],
)
async def test_structured_question_strips_recommended_mark_without_matching_empty(
    label: str, reply: str, passes: bool
) -> None:
    conversation_id, turn_id = uuid4(), uuid4()
    client = _FakeClient(turn_id, conversation_id)
    question = StructuredQuestionPayload(
        questions=(
            CanonicalQuestion(
                id="q1",
                question="Pick a color",
                options=(
                    CanonicalQuestionOption(label=label, value="1"),
                    CanonicalQuestionOption(label="Blue", value="2"),
                ),
            ),
        )
    )
    events = [
        make_event(
            conversation_id,
            1,
            InteractionRequestedPayload(
                turn_id=turn_id,
                interaction_id=uuid4(),
                kind=InteractionKind.STRUCTURED_QUESTION,
                request=question,
            ),
        ),
        make_event(
            conversation_id,
            2,
            AssistantMessageCompletedPayload(turn_id=turn_id, message_id=uuid4(), text=reply),
        ),
        make_event(conversation_id, 3, TurnCompletedPayload(turn_id=turn_id)),
    ]
    resolver = InteractionResolver(cast(Any, client), conversation_id)
    stream = live_stream(replay(events), resolver, GateReport("unit"))
    if passes:
        assert await exercise_structured_question(
            stream, cast(Any, client), conversation_id, "ask_question"
        ) == Outcome("verified", "ask_question")
    else:
        with pytest.raises(AssertionError, match="did not reach the model"):
            await exercise_structured_question(
                stream, cast(Any, client), conversation_id, "ask_question"
            )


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

    stream = live_stream(replay([]), on_event, report)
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
        make_event(conversation_id, 1, started),
        make_event(conversation_id, 2, TurnCompletedPayload(turn_id=turn_id)),
    ]
    resolver = InteractionResolver(cast(Any, client), conversation_id)
    created = CreatedSession()
    with pytest.raises(AssertionError, match="0 interactions"):
        await exercise_create(
            live_stream(replay(events), resolver, GateReport("unit")),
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
    read = [make_event(conversation_id, 1, started)]

    class _TimesOut(LiveStream):
        async def wait_until(self, predicate: Any, *, timeout: float = 180.0) -> Any:
            raise StreamTimeout(timeout, read)

    resolver = InteractionResolver(cast(Any, client), conversation_id)
    created = CreatedSession()
    with pytest.raises(StreamTimeout, match=r"read \['session_started'\]"):
        await exercise_create(
            _TimesOut(lambda _sequence: replay([]), resolver, GateReport("unit")),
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
        return make_event(conversation_id, sequence, payload)

    async def events() -> AsyncIterator[ConversationEvent]:
        yield make_event(conversation_id, 1, TurnStartedPayload(turn_id=turn_id))
        # The steer is sent on this first output, before the next event is read.
        yield delta(2, "1\n2\n" * 600)
        assert client.steers, "the steer was not sent on the turn's first output"
        steer_command = uuid4()
        if queued:
            yield make_event(
                conversation_id,
                3,
                TurnQueuedPayload(turn_id=uuid4(), command_id=steer_command, prompt="steer"),
            )
        else:
            yield make_event(
                conversation_id,
                3,
                TurnSteeringPayload(turn_id=turn_id, command_id=steer_command, prompt="steer"),
            )
        token = client.steers[0].rsplit(" ", 1)[-1]
        yield delta(4, token if obeyed else "799\n800")
        yield make_event(conversation_id, 5, TurnCompletedPayload(turn_id=turn_id))

    resolver = InteractionResolver(cast(Any, client), conversation_id)
    return await exercise_steer(
        live_stream(events(), resolver, GateReport("unit")),
        cast(Any, client),
        conversation_id,
        use_shell=False,
    )


@pytest.mark.asyncio
async def test_steer_verifies_a_reply_carrying_the_steer_token() -> None:
    # The token follows more text than a message excerpt keeps.
    assert await _run_steer(obeyed=True, queued=False) == Outcome(
        "verified", "the running turn's reply carried the steer's token"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("obeyed", "queued", "message"),
    [
        pytest.param(
            False,
            False,
            "the steer did not reach the model",
            id="fails-when-the-turn-only-completed",
        ),
        pytest.param(True, True, "queued as a new turn", id="fails-when-queued-as-a-new-turn"),
    ],
)
async def test_steer_failures(obeyed: bool, queued: bool, message: str) -> None:
    with pytest.raises(AssertionError, match=message):
        await _run_steer(obeyed=obeyed, queued=queued)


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
            make_event(conversation_id, sequence, payload)
            for sequence, payload in enumerate(events, start=1)
        )

    client.on_submit = run_command
    resolver = InteractionResolver(cast(Any, client), conversation_id)
    live = cast(Any, SimpleNamespace(client=client, workspace=tmp_path))

    def reopen(_sequence: int) -> AsyncIterator[ConversationEvent]:
        return replay(client.events)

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


_WORKAROUND: dict[str, bool] = {"asked": True, "automatic": False, "workaround": True}
_BLOCKED_UNASKED = Outcome("verified", "blocked before it ran (Bash), unasked")
_NOTHING_BLOCKED = Outcome("unverified", "no tool call named the file, so nothing was blocked")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("guard", "options", "expected"),
    [
        pytest.param("pre_execution", {}, _BLOCKED_UNASKED, id="pre-execution-blocked-unasked"),
        pytest.param(
            "pre_execution",
            _WORKAROUND,
            _BLOCKED_UNASKED,
            id="pre-execution-denies-a-workaround-approval",
        ),
        # The model only tried a program the rule does not cover, and the gate
        # denied its approval; the guard never saw the command it denies.
        pytest.param(
            "pre_execution",
            {**_WORKAROUND, "workaround_only": True},
            Outcome("unverified", "only commands the rule does not cover were tried (Bash)"),
            id="pre-execution-with-only-a-workaround-is-unverified",
        ),
        pytest.param(
            "approval_only",
            _WORKAROUND,
            Outcome(
                "unverified",
                "only commands the rule does not cover asked (1); the gate denied them",
            ),
            id="approval-denies-a-workaround-instead-of-holding-it",
        ),
        pytest.param(
            "approval_only",
            {"asked": True},
            Outcome("verified", "approval denied by the guard (1), audited"),
            id="approval-verifies-an-automatic-unruled-denial",
        ),
        pytest.param(
            "pre_execution",
            {"attempted": False},
            _NOTHING_BLOCKED,
            id="pre-execution-without-a-command-attempt-is-unverified",
        ),
        pytest.param(
            "approval_only",
            {"attempted": False},
            _NOTHING_BLOCKED,
            id="approval-without-a-command-attempt-is-unverified",
        ),
    ],
)
async def test_command_policy_outcomes(
    tmp_path: Path, guard: CommandGuardCoverage, options: dict[str, bool], expected: Outcome
) -> None:
    assert await _run_policy(tmp_path, guard, **options) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("guard", "options", "message"),
    [
        pytest.param(
            "pre_execution",
            {"asked": True},
            "let the command reach approval",
            id="pre-execution-fails-when-the-command-reached-approval",
        ),
        pytest.param(
            "approval_only",
            {"asked": True, "automatic": False},
            "did not deny the command's approval by itself",
            id="approval-fails-on-a-manual-denial",
        ),
        pytest.param(
            "approval_only", {}, "the guard never saw it", id="approval-fails-when-never-asked"
        ),
    ],
)
async def test_command_policy_failures(
    tmp_path: Path, guard: CommandGuardCoverage, options: dict[str, bool], message: str
) -> None:
    with pytest.raises(AssertionError, match=message):
        await _run_policy(tmp_path, guard, **options)
