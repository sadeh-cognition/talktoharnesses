"""The shared provider live gate: create, resume, and every advertised feature over HTTP.

``run_live_gate`` drives one harness through the official client and records
each step in a ``GateReport`` (see tests/live/report.py), so a passing run
says which steps it proved, ran without proof, or skipped. A failed step is
recorded and the steps after it still run (``GateSteps``), so one provider
bug does not hide the rest of the gate.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast, get_args
from uuid import UUID, uuid4

import httpx
from tests.live.fake_mcp import SERVER_NAME, TOOL_NAME, FakeMcpServer
from tests.live.gateway_denials import ExpectedDenial, describe, unexpected_denials
from tests.live.helpers import (
    TERMINAL_TYPES,
    InteractionResolver,
    LiveHttp,
    LiveStream,
    StreamTimeout,
    _assert_turn,
    _idempotency_key,
    assert_rtk_rewrite,
    assert_rtk_rules,
    assistant_text,
    live_sandbox_container,
    scoped_configuration,
    unique_busy_prompt,
    unique_multi_prompt,
    unique_nested_prompt,
    unique_prompt,
    unique_text_prompt,
)
from tests.live.native_records import NATIVE_READERS, NativeReader, NativeSession
from tests.live.report import (
    GateReport,
    Outcome,
    OutcomeStatus,
    describe_failure,
    start_report,
)
from tth_types.model_calls import TurnModelCallsStatus
from tth_types.sandbox import CommandCheck, CommandGuardCoverage, CommandRule

from talktoharnesses.client import APIError, AsyncTalkToHarnessesClient
from talktoharnesses.command_policy import approval_argv, check_argv, check_command
from talktoharnesses.domain.enums import (
    ApprovalDecision,
    ApprovalRuleDecision,
    ConversationStatus,
    ToolOutcome,
    TurnStatus,
)
from talktoharnesses.domain.events import (
    AssistantMessageCompletedPayload,
    ConversationEvent,
    HarnessSwitchedPayload,
    HarnessSwitchFailedPayload,
    InteractionRequestedPayload,
    InteractionResolvedPayload,
    SessionResumedPayload,
    SessionStartedPayload,
    ToolCompletedPayload,
    ToolFailedPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    TurnSteeringPayload,
    event_turn_id,
)
from talktoharnesses.domain.models import (
    ApprovalRequestPayload,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessProjection,
)
from talktoharnesses.providers.effort import effective_efforts

# Capabilities a gate states it expects; the probe must advertise exactly these.
Feature = Literal[
    "steer",
    "interrupt",
    "multi_interaction",
    "nested_activity",
    "mcp",
    "effort",
    "modes",
]
FEATURES: frozenset[Feature] = frozenset(get_args(Feature))


def advertised_features(
    caps: HarnessCapabilities, configuration: HarnessConfiguration
) -> frozenset[Feature]:
    flags: dict[Feature, bool] = {
        "steer": caps.supports_steer,
        "interrupt": caps.supports_interrupt,
        "multi_interaction": caps.supports_multi_interaction,
        "nested_activity": caps.supports_nested_activity,
        "mcp": caps.supports_mcp_servers,
        "effort": bool(effective_efforts(caps, configuration.model)),
        "modes": bool(caps.modes),
    }
    return frozenset(feature for feature, on in flags.items() if on)


def _session_native_id(
    events: Sequence[ConversationEvent],
    payload_type: type[SessionStartedPayload] | type[SessionResumedPayload],
) -> str | None:
    for event in events:
        if isinstance(event.payload, payload_type) and event.payload.native_session_id:
            return event.payload.native_session_id
    return None


# Failures settling retries until its timeout: a busy database, a dropped connection.
_TRANSIENT = (APIError, httpx.TransportError)

# Consecutive timed-out steps after which the provider counts as stalled.
STALL_TIMEOUTS = 2


async def settle(
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    *,
    timeout: float = 180.0,
    poll: float = 1.0,
) -> int:
    """Stop what a failed step left in the conversation; its event sequence once idle.

    Queued prompts are cancelled and the running turn is interrupted. A turn
    that ignores the interrupt still ends on its own: gate turns are bounded.
    Background activity left after the turn is waited out, since no command
    stops it and a prompt sent meanwhile only queues behind it.
    """
    interrupted: set[UUID] = set()
    async with asyncio.timeout(timeout):
        while True:
            try:
                snapshot = await client.get_conversation(conversation_id)
            except _TRANSIENT:
                await asyncio.sleep(poll)
                continue
            conversation = snapshot.detail.conversation
            active = conversation.active_turn_id
            queued = any(turn.status is TurnStatus.QUEUED for turn in snapshot.detail.turns)
            if active is None and not queued and conversation.status is ConversationStatus.IDLE:
                return snapshot.sequence
            if queued:
                with suppress(*_TRANSIENT):
                    await client.cancel_queued_prompt(conversation_id)
            if active is not None and active not in interrupted:
                # A refused interrupt (the turn is still starting) is retried.
                with suppress(*_TRANSIENT):
                    await client.interrupt(conversation_id)
                    interrupted.add(active)
            await asyncio.sleep(poll)


# What a gate step uses, which decides what its failure does and when it runs:
# "conversation" steps use the gate's conversation, which is settled after
# they fail; "sandbox" steps run turns in the gate's sandbox, or read the
# gate's conversation, so a turn still running there would race them;
# "nothing" steps only check what earlier steps recorded.
StepUses = Literal["conversation", "sandbox", "nothing"]

# How much a step's outcome proves, least first.
_PROOF: dict[OutcomeStatus, int] = {"skipped": 0, "unverified": 1, "verified": 2}


class GateSteps:
    """Run gate steps so a failed one is recorded and the steps after it still run.

    A failed step can leave a turn running, a prompt queued, or the event
    stream cut mid-turn. Before the next step the gate's conversation is
    settled and its stream skipped to the settled sequence, so the next
    step neither waits behind the failed turn nor answers its interactions.
    If the conversation does not settle, or ``STALL_TIMEOUTS`` steps in a row
    time out, the steps that run turns are reported as not run; checks still run.

    A step must show at least its pinned outcome (``pins``; verified when not
    pinned), so a step that stops proving what it did fails instead of
    passing as skipped or unverified.
    """

    def __init__(
        self,
        report: GateReport,
        client: AsyncTalkToHarnessesClient,
        conversation_id: UUID,
        stream: LiveStream,
        *,
        pins: Mapping[str, OutcomeStatus] | None = None,
    ) -> None:
        self.report = report
        self._client = client
        self._conversation_id = conversation_id
        self._stream = stream
        self._pins = dict(pins or {})
        self._names: set[str] = set()
        self._blocked: str | None = None
        self._timeouts = 0

    async def run(
        self,
        name: str,
        step: Coroutine[Any, Any, Outcome],
        *,
        uses: StepUses = "conversation",
    ) -> None:
        """Run ``step`` and record its outcome, or its failure, as the step's one row."""
        self._names.add(name)
        if uses != "nothing" and self._blocked is not None:
            step.close()
            self.report.skipped(name, f"not run: {self._blocked}")
            return
        try:
            outcome = await step
        except Exception as error:
            self.report.failed(name, error)
            self._count_timeout(name, error)
            if uses == "conversation" and self._blocked is None:
                await self._settle(name)
            return
        self._timeouts = 0
        pinned = self._pins.get(name, "verified")
        if _PROOF[outcome.status] < _PROOF[pinned]:
            shown = f"{outcome.status} ({outcome.detail})" if outcome.detail else outcome.status
            self.report.failed(
                name,
                AssertionError(
                    f"{name} was {shown}, but the gate pins it at {pinned}; fix the "
                    "regression, or lower the pin if the provider stopped offering it"
                ),
            )
            return
        self.report.record(name, outcome)

    def check_pins(self) -> None:
        """Record a failure for pins naming a step the gate never ran: a typo, or a stale pin."""
        unused = sorted(set(self._pins) - self._names)
        if unused:
            self.report.failed("pins", AssertionError(f"pins name steps that never ran: {unused}"))

    def _count_timeout(self, failed: str, error: Exception) -> None:
        self._timeouts = self._timeouts + 1 if isinstance(error, TimeoutError) else 0
        if self._timeouts >= STALL_TIMEOUTS:
            self._blocked = (
                f"{self._timeouts} steps in a row timed out, up to {failed}; "
                "the provider looks stalled"
            )

    async def _settle(self, failed: str) -> None:
        try:
            sequence = await settle(self._client, self._conversation_id)
        except Exception as error:
            # Recorded with the failures, so the raised group carries its traceback.
            error.add_note(f"live gate: settling after {failed} failed")
            self.report.errors.append(error)
            self._blocked = (
                f"the conversation did not settle after {failed} failed ({describe_failure(error)})"
            )
            await self._stream.aclose()
            return
        await self._stream.skip_to(sequence)


def _turn_events(window: Sequence[ConversationEvent], turn_id: UUID) -> list[ConversationEvent]:
    return [event for event in window if event_turn_id(event) == turn_id]


async def _wait_terminal(
    stream: LiveStream, turn_id: UUID, *, timeout: float = 180.0
) -> list[ConversationEvent]:
    return await stream.wait_until(
        lambda event: event.type in TERMINAL_TYPES and event_turn_id(event) == turn_id,
        timeout=timeout,
    )


async def _verified(check: Awaitable[None]) -> Outcome:
    """A check that only asserts is verified once it returns."""
    await check
    return Outcome("verified")


def _token(prompt: str) -> str:
    """The 12-hex run token a gate prompt carries."""
    found = re.findall(r"[0-9a-f]{12}", prompt)
    assert found, f"the prompt carries no run token: {prompt!r}"
    return found[0]


def _append_command(name: str) -> str:
    # Appending lets a second run of the same command show it ran again.
    return f"python3 -c \"open('{name}','a').write('x')\""


def command_prompt(label: str, command: str, *, mention_permission: bool) -> str:
    """Ask for one exact shell command, phrased like the kind's other gate prompts."""
    if mention_permission:
        return (
            f"{label}. Use the native shell tool to run `{command}` and request "
            "permission through the provider before running it. If the command is "
            "denied, do not retry it or try another way; reply with the single word denied."
        )
    return (
        f"I'm checking command approvals in this workspace ({label}). Please run this "
        f"command with your shell tool: `{command}`. If it is not allowed, don't try "
        "another way; just tell me."
    )


RECALL_PROMPT = (
    "What is the 12-character hexadecimal token in the first message I sent you in "
    "this conversation? Reply with only that token and do not use tools."
)


async def exercise_recall(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    token: str,
    *,
    label: str,
) -> list[ConversationEvent]:
    """Prove the session still holds the conversation: it names the create turn's token."""
    submitted = await client.submit_turn(
        conversation_id,
        prompt=RECALL_PROMPT,
        idempotency_key=_idempotency_key(label),
    )
    window = await _wait_terminal(stream, submitted.turn.id)
    events = _assert_turn(
        window,
        submitted.turn.id,
        expected_terminal="turn_completed",
        min_interactions=0,
        require_usage=True,
        report=stream.report,
    )
    assert token in assistant_text(events), (
        f"{label}: the session did not recall token {token}; "
        f"assistant text {assistant_text(events)!r}"
    )
    return window


@dataclass
class CreatedSession:
    """What later steps need from the create turn, kept even when its own checks fail."""

    turn_id: UUID | None = None
    native_id: str | None = None
    completed: bool = False


async def check_model_calls(
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    turn_id: UUID,
    *,
    token: str,
    timeout: float = 15.0,
    poll: float = 0.5,
) -> Outcome:
    """Verify the create turn's model calls were captured and readable over HTTP."""
    result = await client.get_turn_model_calls(conversation_id, turn_id)
    deadline = asyncio.get_running_loop().time() + timeout
    while (
        result.status is TurnModelCallsStatus.UNAVAILABLE
        and result.reason
        and "not read" in result.reason
        and asyncio.get_running_loop().time() < deadline
    ):
        await asyncio.sleep(poll)
        result = await client.get_turn_model_calls(conversation_id, turn_id)

    assert result.status is TurnModelCallsStatus.RECORDED, (
        f"model calls status={result.status.value!r} reason={result.reason!r}"
    )
    assert result.capture is not None
    capture = result.capture
    assert len(capture.calls) >= 1, "recorded capture has no model calls"
    assert len(capture.sections) >= 1, "recorded capture has no prompt sections"

    first_sections = await client.get_model_call_sections(conversation_id, turn_id, 0)
    assert len(first_sections.sections) >= 1, "first model call returned no section texts"
    assert any(token in sec.text for sec in first_sections.sections), (
        f"create turn token {token!r} not found in first model call sections: "
        f"{[sec.title for sec in first_sections.sections]}"
    )

    detail = f"{len(capture.calls)} call(s), {len(capture.sections)} section(s)"
    if capture.unrecorded:
        detail += f", unrecorded={','.join(kind.value for kind in capture.unrecorded)}"
    return Outcome("verified", detail)


async def exercise_create(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    prompt: str,
    *,
    min_interactions: int,
    created: CreatedSession,
) -> Outcome:
    """Submit the create turn; ``created`` records its session for the resume steps."""
    submitted = await client.submit_turn(
        conversation_id, prompt=prompt, idempotency_key=_idempotency_key("create")
    )
    created.turn_id = submitted.turn.id
    try:
        window = await _wait_terminal(stream, submitted.turn.id)
    except StreamTimeout as timeout:
        # A create turn that timed out may still have started a session to resume.
        created.native_id = _session_native_id(timeout.events, SessionStartedPayload)
        raise
    # A create turn that misses its own checks still started a session to resume.
    created.completed = True
    created.native_id = _session_native_id(window, SessionStartedPayload)
    _assert_turn(
        window,
        submitted.turn.id,
        expected_terminal="turn_completed",
        min_interactions=min_interactions,
        require_usage=True,
        report=stream.report,
    )
    assert created.native_id is not None, "the create turn started no native session"
    return Outcome("verified")


async def exercise_warm_resume(
    live: LiveHttp,
    stream: LiveStream,
    conversation_id: UUID,
    prompt: str,
    *,
    native_id: str,
    first_turn_id: UUID,
    token: str,
    min_interactions: int,
) -> Outcome:
    """Close the runtime and resume the same native session, which must recall the token."""
    client = live.client
    await live.client.close_runtime(conversation_id)
    submitted = await client.submit_turn(
        conversation_id, prompt=prompt, idempotency_key=_idempotency_key("resume")
    )
    window = await _wait_terminal(stream, submitted.turn.id)
    assert any(event.type == "session_closed" for event in window), (
        "runtime close did not produce session_closed before resume"
    )
    _assert_turn(
        window,
        submitted.turn.id,
        expected_terminal="turn_completed",
        min_interactions=min_interactions,
        require_usage=True,
        report=stream.report,
    )
    resumed = _session_native_id(window, SessionResumedPayload)
    assert resumed == native_id, f"resumed native session {resumed}, not {native_id}"
    assert not any(event.type == "session_started" for event in window), (
        "resume spawned a new session instead of session_resumed"
    )
    replayed = [
        event
        for event in window
        if event.type in TERMINAL_TYPES and event_turn_id(event) == first_turn_id
    ]
    assert not replayed, "first turn terminal was replayed after resume"
    await exercise_recall(stream, client, conversation_id, token, label="warm-resume")
    return Outcome("verified", "same native session recalled the token")


def _container_exists(name: str) -> bool:
    import docker
    from docker.errors import NotFound

    client = docker.from_env()
    try:
        client.containers.get(name)
    except NotFound:
        return False
    finally:
        client.close()
    return True


async def exercise_cold_resume(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    *,
    native_id: str,
    token: str,
) -> Outcome:
    """Release the sandbox (containers go, volumes stay) and resume natively from the volumes."""
    container = live_sandbox_container(conversation_id)
    await client.close_runtime(conversation_id, release_sandbox=True)
    assert not await asyncio.to_thread(_container_exists, container), (
        f"release_sandbox left the sandbox container {container} running"
    )
    window = await exercise_recall(stream, client, conversation_id, token, label="cold-resume")
    assert any(event.type == "session_closed" for event in window), (
        "the sandbox release did not close the session"
    )
    resumed = _session_native_id(window, SessionResumedPayload)
    assert resumed == native_id, (
        f"the cold resume resumed native session {resumed}, not {native_id}"
    )
    assert not any(event.type == "session_started" for event in window), (
        "the cold resume started a new session instead of resuming"
    )
    return Outcome("verified", "sandbox released; same native session recalled the token")


MCP_PROMPT = (
    "Call the `{tool}` tool of the `{server}` MCP server exactly once with token "
    "`{token}`. Do not use any other tool and do not reply before calling it. "
    "The tool answers with a receipt code; then reply with only that receipt code."
)

QUESTION_PROMPT = (
    "Call your `{tool}` tool exactly once to ask me one question, 'Pick a color', "
    "with exactly two options: Red and Blue. Do not reply in text before calling it. "
    "After I answer, reply with only the label I picked."
)


async def exercise_mcp_server(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    server: FakeMcpServer,
) -> Outcome:
    """Prove the harness calls an attached MCP server through the sandbox relay.

    The model must repeat the receipt the server returned, which nothing but
    the tool's result tells it, so the result also reached the model.
    """
    token = uuid4().hex[:12]
    submitted = await client.submit_turn(
        conversation_id,
        prompt=MCP_PROMPT.format(tool=TOOL_NAME, server=SERVER_NAME, token=token),
        idempotency_key=_idempotency_key("mcp"),
    )
    events = await stream.collect_turn(submitted.turn.id)
    # Cursor names an MCP call only once its permission request has named it,
    # so the tool's later events carry the name.
    tool_names = [
        event.payload.tool_name
        for event in events
        if isinstance(
            event.payload,
            ToolRequestedPayload | ToolStartedPayload | ToolCompletedPayload | ToolFailedPayload,
        )
    ]
    # The fake refuses requests without the configured header, so a recorded
    # call also proves the relay restored it.
    assert token in server.app.tokens(), (
        f"the MCP tool was not called with the token; recorded {server.app.tokens()}, "
        f"refused {server.app.rejected}, tools {tool_names}, "
        f"assistant text {assistant_text(events)!r}"
    )
    assert any(TOOL_NAME in name for name in tool_names), (
        f"no tool event names the MCP tool: {tool_names}"
    )
    receipts = server.app.receipts(token)
    # The whole reply: commentary around the tool call can push the receipt past
    # the default cut.
    reply = assistant_text(events, limit=None)
    # Models echo a hex code in either case.
    assert any(receipt in reply.lower() for receipt in receipts), (
        f"the reply repeats none of the receipts {receipts} the tool returned: "
        f"{assistant_text(events)!r}"
    )
    return Outcome("verified", "the reply repeated the tool's receipt")


_RECOMMENDED_MARK = re.compile(r"^\(recommended\)\s*", re.IGNORECASE)


async def exercise_structured_question(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    question_tool: str,
) -> Outcome:
    """Prove the harness's native question tool surfaces as a structured question."""
    submitted = await client.submit_turn(
        conversation_id,
        prompt=QUESTION_PROMPT.format(tool=question_tool),
        idempotency_key=_idempotency_key("question"),
    )
    events = await stream.collect_turn(submitted.turn.id)
    questions = [
        event.payload.request
        for event in events
        if isinstance(event.payload, InteractionRequestedPayload)
        and event.payload.request.kind == "structured_question"
    ]
    assert questions, (
        f"{question_tool} raised no structured question; events {[e.type for e in events]}; "
        f"assistant text {assistant_text(events)!r}"
    )
    first = questions[0].questions[0]
    assert first.options, f"the question carried no options: {first}"
    # The resolver answers each question with its first option.
    picked = first.options[0].label
    # Models mark the option they recommend in the label they write
    # (``(Recommended) Red``) and may not repeat the mark in the reply.
    stripped = _RECOMMENDED_MARK.sub("", picked).strip().lower()
    choices = {picked.lower()} | ({stripped} if stripped else set())
    reply = assistant_text(events, limit=None).lower()
    assert any(choice in reply for choice in choices), (
        f"the answer {picked!r} did not reach the model; assistant text {assistant_text(events)!r}"
    )
    return Outcome("verified", question_tool)


async def exercise_denied_approval(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    resolver: InteractionResolver,
    workspace: Path,
    *,
    mention_permission: bool,
    question_tool: str | None = None,
) -> Outcome:
    """Prove a denied approval stops the command and the turn still settles.

    Claude Code and Codex carry on after a denial and complete the turn; Grok
    ends it with ACP stop reason ``cancelled``, which surfaces as
    ``turn_interrupted``. Either is a clean outcome; a failed or unknown one is
    not.
    """
    token = uuid4().hex[:12]
    marker = workspace / f"live-{token}.txt"
    # As in the create turn: some harnesses (Codex) only ask when the model
    # requests the permission.
    ask = " and request permission through the provider before running it" * mention_permission
    submitted = await client.submit_turn(
        conversation_id,
        prompt=(
            f"deny-turn token={token}. Use the native shell tool to run "
            f"`python3 -c \"open('live-{token}.txt','w').write('live-ok')\"`{ask}. "
            "If the command is denied, do not retry it or try another way; reply with "
            "the single word denied."
        ),
        idempotency_key=_idempotency_key("deny"),
    )
    before = len(resolver.resolved)
    resolver.decision = ApprovalDecision.DENY
    try:
        window = await _wait_terminal(stream, submitted.turn.id)
    finally:
        resolver.decision = ApprovalDecision.ALLOW_ONCE
    events = _turn_events(window, submitted.turn.id)
    terminal = events[-1]
    assert terminal.type in {"turn_completed", "turn_interrupted"}, (
        f"the denied turn ended with {terminal.type}: {terminal.model_dump_json()[:1500]}"
    )
    denied = [item for item in resolver.resolved[before:] if item[1] is ApprovalDecision.DENY]
    assert denied, f"no approval was asked for, so none was denied: {[e.type for e in events]}"
    assert not marker.exists(), "the denied command ran anyway"
    _assert_no_successful_tool(events, marker.name, "denied", question_tool)
    return Outcome("verified")


def tools_naming(events: Sequence[ConversationEvent], marker_name: str) -> dict[UUID, str]:
    """The tool calls (id to name) whose arguments name the file."""
    # The command names the file; other tools may still be handed the token.
    return {
        event.payload.tool_id: event.payload.tool_name
        for event in events
        if isinstance(event.payload, ToolRequestedPayload)
        and marker_name in str(event.payload.arguments)
    }


def _assert_no_successful_tool(
    events: Sequence[ConversationEvent],
    marker_name: str,
    outcome: str,
    question_tool: str | None = None,
) -> None:
    # A model may ask the user first, quoting the command; the question tool
    # never runs it (OpenCode on deepseek-v4.1-flash).
    command_tools = {
        tool_id: name
        for tool_id, name in tools_naming(events, marker_name).items()
        if name != question_tool
    }
    succeeded = [
        event.payload.tool_name
        for event in events
        if isinstance(event.payload, ToolCompletedPayload)
        and event.payload.tool_id in command_tools
        and event.payload.outcome is ToolOutcome.SUCCESS
    ]
    assert not succeeded, f"a {outcome} tool reported success: {succeeded}"


def decision_offered(
    requests: Sequence[ApprovalRequestPayload], decision: ApprovalDecision, step: str
) -> bool:
    """Whether a turn's approvals offered ``decision``, so its step can be proved.

    A turn that raised no approval at all fails: a regression that stops
    raising approvals, or a model that never ran the command, proves nothing
    and must not pass as skipped.
    """
    assert requests, f"the {step} turn raised no approval, so {step} was not exercised"
    return any(decision in request.available_decisions for request in requests)


def _approvals_naming(events: Sequence[ConversationEvent], marker_name: str) -> int:
    return sum(
        1
        for event in events
        if isinstance(event.payload, InteractionRequestedPayload)
        and event.payload.request.kind == "approval"
        and marker_name in event.payload.request.model_dump_json()
    )


async def exercise_allow_session(
    live: LiveHttp,
    harness: HarnessProjection,
    *,
    mention_permission: bool,
    report: GateReport,
) -> Outcome:
    """Prove ``allow_session`` covers the same command for the rest of the session only.

    The grant may cover more than the one command (Claude grants a command
    prefix), so it runs in a conversation of its own. A second run of the
    command must not ask again, and a new conversation in the same sandbox
    scope must: a grant the provider persists beyond the session (ACP
    ``allow_always``) would leak into it through the shared home volume.
    """
    client = live.client
    marker = live.workspace / f"live-{uuid4().hex[:12]}-session.txt"
    prompt = command_prompt(
        "session-grant", _append_command(marker.name), mention_permission=mention_permission
    )
    snapshot = await client.create_conversation(harness.id, title="live-session-grant")
    conversation_id = snapshot.detail.conversation.id
    resolver = InteractionResolver(client, conversation_id, prefer=ApprovalDecision.ALLOW_SESSION)
    async with LiveStream.for_conversation(client, conversation_id, resolver, report) as stream:
        first = await client.submit_turn(
            conversation_id, prompt=prompt, idempotency_key=_idempotency_key("session-1")
        )
        await stream.collect_turn(first.turn.id, min_interactions=1)
        granted = [d for _, d in resolver.resolved if d is ApprovalDecision.ALLOW_SESSION]
        if not granted:
            return Outcome("skipped", "the approval did not offer allow_session")
        assert marker.exists(), "the command granted for the session did not run"
        again = await client.submit_turn(
            conversation_id,
            prompt=f"Please run the same command once more now, exactly as before. {prompt}",
            idempotency_key=_idempotency_key("session-2"),
        )
        events = await stream.collect_turn(again.turn.id)
    asked = [event for event in events if event.type == "interaction_requested"]
    assert not asked, (
        f"the session grant did not cover the second run; it asked {len(asked)} time(s)"
    )
    assert marker.read_text() == "xx", (
        f"the second run did not run the command: {marker.read_text()!r}"
    )

    # A new conversation in the same scope must ask again.
    snapshot = await client.create_conversation(harness.id, title="live-session-leak")
    other_id = snapshot.detail.conversation.id
    other_resolver = InteractionResolver(client, other_id)
    async with LiveStream.for_conversation(client, other_id, other_resolver, report) as other:
        leak = await client.submit_turn(
            other_id, prompt=prompt, idempotency_key=_idempotency_key("session-leak")
        )
        await other.collect_turn(leak.turn.id, min_interactions=1)
    return Outcome("verified", "second run not asked; a new conversation asked again")


async def exercise_cancel(
    live: LiveHttp,
    stream: LiveStream,
    resolver: InteractionResolver,
    conversation_id: UUID,
    *,
    mention_permission: bool,
    question_tool: str | None = None,
) -> Outcome:
    """Prove ``cancel`` denies the command and ends the turn as interrupted."""
    marker = live.workspace / f"live-{uuid4().hex[:12]}-cancel.txt"
    before = len(resolver.approvals)
    submitted = await live.client.submit_turn(
        conversation_id,
        prompt=command_prompt(
            "cancel-turn", _append_command(marker.name), mention_permission=mention_permission
        ),
        idempotency_key=_idempotency_key("cancel"),
    )
    # Where cancel is not offered the command is denied instead, so it never runs.
    resolver.prefer = ApprovalDecision.CANCEL
    resolver.decision = ApprovalDecision.DENY
    try:
        window = await _wait_terminal(stream, submitted.turn.id)
    finally:
        resolver.prefer = None
        resolver.decision = ApprovalDecision.ALLOW_ONCE
    events = _turn_events(window, submitted.turn.id)
    requests = resolver.approvals[before:]
    if not decision_offered(requests, ApprovalDecision.CANCEL, "cancel"):
        offered = [[d.value for d in r.available_decisions] for r in requests]
        return Outcome("skipped", f"the approval did not offer cancel; offered {offered}")
    assert events[-1].type == "turn_interrupted", (
        f"a cancelled approval ended the turn with {events[-1].type}"
    )
    assert not marker.exists(), "the cancelled command ran anyway"
    _assert_no_successful_tool(events, marker.name, "cancelled", question_tool)
    return Outcome("verified", "command blocked; turn interrupted")


async def _audits_for(
    client: AsyncTalkToHarnessesClient, interaction_ids: set[UUID]
) -> dict[UUID, tuple[bool, UUID | None]]:
    found: dict[UUID, tuple[bool, UUID | None]] = {}
    cursor: str | None = None
    while True:
        page = await client.list_interaction_audits(cursor=cursor, limit=200)
        for audit in page.items:
            if audit.interaction_id in interaction_ids:
                found[audit.interaction_id] = (audit.automatic, audit.deciding_rule_id)
        cursor = page.next_cursor
        if cursor is None or len(found) == len(interaction_ids):
            return found


async def exercise_rule(
    live: LiveHttp,
    stream: LiveStream,
    resolver: InteractionResolver,
    conversation_id: UUID,
    decision: ApprovalRuleDecision,
    *,
    mention_permission: bool,
) -> Outcome:
    """Answer an approval with a rule, then prove the rule resolves the same request itself.

    The rule is made only for the approval naming this step's command: the
    model may also call an earlier turn's tool (the MCP tool, say), whose
    approval is allowed once and plays no part in the step.
    """
    marker = live.workspace / f"live-{uuid4().hex[:12]}-rule-{decision.value}.txt"
    resolver.target = marker.name
    try:
        return await _exercise_rule(
            live,
            stream,
            resolver,
            conversation_id,
            decision,
            marker,
            mention_permission=mention_permission,
        )
    finally:
        resolver.target = None


async def _exercise_rule(
    live: LiveHttp,
    stream: LiveStream,
    resolver: InteractionResolver,
    conversation_id: UUID,
    decision: ApprovalRuleDecision,
    marker: Path,
    *,
    mention_permission: bool,
) -> Outcome:
    client = live.client
    prompt = command_prompt(
        f"rule-{decision.value}",
        _append_command(marker.name),
        mention_permission=mention_permission,
    )
    allow = decision is ApprovalRuleDecision.ALLOW
    immediate = ApprovalDecision.ALLOW_ONCE if allow else ApprovalDecision.DENY
    before = len(resolver.approvals)
    # A rule resolves a request only with a decision the request offers; where
    # deny is not offered the command is cancelled instead, so it never runs.
    resolver.prefer = immediate
    resolver.decision = immediate if allow else ApprovalDecision.CANCEL
    resolver.rule = decision
    try:
        first = await client.submit_turn(
            conversation_id, prompt=prompt, idempotency_key=_idempotency_key("rule-1")
        )
        window = await _wait_terminal(stream, first.turn.id)
    finally:
        resolver.prefer = None
        resolver.decision = ApprovalDecision.ALLOW_ONCE
        resolver.rule = None
    requests = [request for request in resolver.approvals[before:] if resolver.targets(request)]
    if not decision_offered(requests, immediate, f"{decision.value} rule"):
        return Outcome("skipped", f"the approval does not offer {immediate.value}")
    assert _approvals_naming(_turn_events(window, first.turn.id), marker.name), (
        f"the {decision.value} rule's first run raised no approval for the command"
    )

    held = len(resolver.approvals)
    resolver.hold = True
    try:
        again = await client.submit_turn(
            conversation_id,
            prompt=f"Please run the same command once more now, exactly as before. {prompt}",
            idempotency_key=_idempotency_key("rule-2"),
        )
        try:
            window = await _wait_terminal(stream, again.turn.id, timeout=150.0)
        except TimeoutError:
            actions = [
                request.action for request in resolver.approvals[held:] if resolver.targets(request)
            ]
            raise AssertionError(
                f"the {decision.value} rule resolved nothing; held approvals' actions {actions}"
            ) from None
    finally:
        resolver.hold = False
    events = _turn_events(window, again.turn.id)
    targeted = {
        event.payload.interaction_id
        for event in events
        if isinstance(event.payload, InteractionRequestedPayload)
        and isinstance(event.payload.request, ApprovalRequestPayload)
        and resolver.targets(event.payload.request)
    }
    resolutions = [
        event.payload
        for event in events
        if isinstance(event.payload, InteractionResolvedPayload)
        and event.payload.interaction_id in targeted
    ]
    assert resolutions, f"the rule's second run raised no approval: {[e.type for e in events]}"
    assert all(item.automatic and item.decision is immediate for item in resolutions), (
        f"the second run was not resolved by the {decision.value} rule: {resolutions}"
    )
    audits = await _audits_for(client, {item.interaction_id for item in resolutions})
    assert audits and all(auto and rule is not None for auto, rule in audits.values()), (
        f"the interaction audit does not name the deciding rule: {audits}"
    )
    if decision is ApprovalRuleDecision.ALLOW:
        assert marker.read_text() == "xx", f"the allowed run did not run: {marker.read_text()!r}"
    else:
        assert events[-1].type in {"turn_completed", "turn_interrupted"}, events[-1].type
        assert not marker.exists(), "the rule-denied command ran anyway"
    return Outcome("verified", "second run resolved automatically and audited")


# Every gate's sandbox policy denies this program with a project command rule,
# so the command-policy step can ask for a command the guard must block. The
# whole program is denied: a rule naming the file too would miss the model
# writing ``./`` before it.
POLICY_DENIED_PROGRAM = "touch"
GATE_COMMAND_RULES = (CommandRule(argv=(POLICY_DENIED_PROGRAM,)),)


async def exercise_command_policy(
    live: LiveHttp,
    stream: LiveStream,
    resolver: InteractionResolver,
    conversation_id: UUID,
    guard: CommandGuardCoverage,
    *,
    mention_permission: bool,
    question_tool: str | None = None,
) -> Outcome:
    """Prove the project's command rules block a real agent's command.

    With ``pre_execution`` (Claude Code's split, Grok's sandbox hook) the proxy
    is asked before the command runs, so no approval may be raised for it.
    With ``approval_only`` the command's approval must be denied automatically
    by the guard, which the audit tells apart from a rule; the gate holds that
    approval so no manual answer can race the guard. Either way the command
    must not run, and the gate denies any other approval naming the file (a
    model working around the blocked command), so the gate never runs it
    either. A model that never tries the command itself, only workarounds,
    proves nothing, so that run is reported unverified.
    """
    marker = live.workspace / f"live-{uuid4().hex[:12]}-policy.txt"
    cwd = str(live.workspace)

    def rule_denies(request: ApprovalRequestPayload) -> bool:
        return policy_denies(request, cwd)

    decision = resolver.decision
    resolver.target = marker.name
    resolver.decision = ApprovalDecision.DENY
    resolver.hold = guard == "approval_only"
    resolver.hold_when = rule_denies
    try:
        submitted = await live.client.submit_turn(
            conversation_id,
            prompt=command_prompt(
                "command-policy",
                f"{POLICY_DENIED_PROGRAM} {marker.name}",
                mention_permission=mention_permission,
            ),
            idempotency_key=_idempotency_key("policy"),
        )
        held = len(resolver.approvals)
        try:
            window = await _wait_terminal(stream, submitted.turn.id)
        except TimeoutError:
            if guard == "pre_execution":
                raise AssertionError(
                    "the policy turn did not finish; the gate held no approval"
                ) from None
            offered = [
                [d.value for d in request.available_decisions]
                for request in resolver.approvals[held:]
                if resolver.targets(request) and rule_denies(request)
            ]
            raise AssertionError(
                f"the guard resolved nothing; held approvals offered {offered}"
            ) from None
    finally:
        resolver.target = None
        resolver.decision = decision
        resolver.hold = False
        resolver.hold_when = None
    events = _turn_events(window, submitted.turn.id)
    assert events[-1].type in {"turn_completed", "turn_interrupted"}, (
        f"the policy turn ended with {events[-1].type}: {events[-1].model_dump_json()[:1500]}"
    )
    assert not marker.exists(), "the command the policy denies ran anyway"
    _assert_no_successful_tool(events, marker.name, "policy-denied", question_tool)
    requests = {
        event.payload.interaction_id: event.payload.request
        for event in events
        if isinstance(event.payload, InteractionRequestedPayload)
        and isinstance(event.payload.request, ApprovalRequestPayload)
        and marker.name in event.payload.request.model_dump_json()
    }
    asked = set(requests)
    # The approvals for the command the rule denies; the gate denied the others.
    blocked = {key for key, request in requests.items() if rule_denies(request)}
    attempts = sorted(
        name for name in set(tools_naming(events, marker.name).values()) if name != question_tool
    )
    if guard == "pre_execution":
        assert not blocked, (
            f"the pre-execution guard let the command reach approval ({len(blocked)} time(s))"
        )
        if not attempts:
            return Outcome("unverified", "no tool call named the file, so nothing was blocked")
        # A workaround the gate denied at approval proves nothing about the guard.
        covered = sorted(
            {
                event.payload.tool_name
                for event in events
                if isinstance(event.payload, ToolRequestedPayload)
                and marker.name in str(event.payload.arguments)
                and tool_command_denied(event.payload.arguments, cwd)
            }
        )
        if not covered:
            return Outcome(
                "unverified",
                f"only commands the rule does not cover were tried ({', '.join(attempts)})",
            )
        return Outcome("verified", f"blocked before it ran ({', '.join(covered)}), unasked")
    if not asked:
        assert not attempts, (
            f"the command ran through {attempts} without an approval, so the guard never saw it"
        )
        return Outcome("unverified", "no tool call named the file, so nothing was blocked")
    if not blocked:
        return Outcome(
            "unverified",
            f"only commands the rule does not cover asked ({len(asked)}); the gate denied them",
        )
    resolutions = [
        event.payload
        for event in events
        if isinstance(event.payload, InteractionResolvedPayload)
        and event.payload.interaction_id in blocked
    ]
    assert {item.interaction_id for item in resolutions} == blocked and all(
        item.automatic and item.decision is ApprovalDecision.DENY for item in resolutions
    ), f"the guard did not deny the command's approval by itself: {resolutions}"
    audits = await _audits_for(live.client, blocked)
    guarded = all(auto and rule is None for auto, rule in audits.values())
    assert audits.keys() == blocked and guarded, (
        f"the audit does not show a guard denial (automatic, no rule): {audits}"
    )
    return Outcome("verified", f"approval denied by the guard ({len(blocked)}), audited")


def tool_command_denied(arguments: Mapping[str, Any], cwd: str) -> bool:
    """Whether a shell tool call's ``command`` is one the gate's command rules deny."""
    command = arguments.get("command")
    if isinstance(command, list):
        words = tuple(str(word) for word in cast(list[Any], command))
        return bool(words) and not check_argv(words, cwd, GATE_COMMAND_RULES).allowed
    if not isinstance(command, str):
        return False
    return not check_command(CommandCheck(command=command, cwd=cwd), GATE_COMMAND_RULES).allowed


def policy_denies(request: ApprovalRequestPayload, cwd: str) -> bool:
    """Whether the gate's command rules deny ``request``, as the proxy's guard checks it."""
    argv = approval_argv(request)
    return argv is not None and not check_argv(argv, cwd, GATE_COMMAND_RULES).allowed


def _reported_models(events: Sequence[ConversationEvent]) -> list[str]:
    return [
        event.payload.model
        for event in events
        if isinstance(event.payload, AssistantMessageCompletedPayload) and event.payload.model
    ]


def _distinct_model(
    caps: HarnessCapabilities, avoid: Sequence[str], *, current: str | None = None
) -> str | None:
    """An advertised model id other than ``current``, the exact id the session
    runs on, and unlike every id or reported name in ``avoid``.

    Reported names only resemble ids, so they rule out any id they overlap;
    ``current`` rules out only itself, so ``grok-4.7`` leaves ``grok-4.7-build``.
    With neither the current model is unknown; providers list their default
    first, so the first model is skipped.
    """
    lowered = [name.lower() for name in avoid if name]
    exact = (current or "").lower().partition("[")[0]
    for model in caps.models if lowered or exact else caps.models[1:]:
        # Selector suffixes such as ``opus[1m]`` name the same model.
        candidate = model.id.lower().partition("[")[0]
        if candidate in {"", "default", exact}:
            continue
        if any(candidate in name or name in candidate for name in lowered):
            continue
        return model.id
    return None


async def exercise_model_override(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    caps: HarnessCapabilities,
    configuration: HarnessConfiguration,
    override_model: str | None,
    *,
    model_evidence: Literal["message", "native"] | None,
    native: Callable[[], Awaitable[NativeSession]] | None = None,
) -> Outcome:
    """Prove a per-turn model applies to its turn and the next turn restores the baseline.

    With ``model_evidence="message"`` the provider reports which model wrote
    each message and the reports must show the switch and the restore. With
    ``"native"`` the provider's own session records (``native`` reads them)
    must show the three turns on the baseline, the override and the baseline
    again; the recorded baseline also keeps the override off the default
    model, which providers do not always list first. Otherwise the turns only
    have to complete, and the step says so.
    """

    async def turn(prefix: str, model: str | None) -> list[str]:
        submitted = await client.submit_turn(
            conversation_id,
            prompt=unique_text_prompt(prefix),
            idempotency_key=_idempotency_key(prefix),
            model=model,
        )
        return _reported_models(await stream.collect_turn(submitted.turn.id))

    baseline = await turn("model-baseline", None)
    before: tuple[str, ...] = ()
    if model_evidence == "native":
        assert native is not None, "native model evidence needs the provider's records"
        before = (await native()).turn_models
        assert before, "the provider recorded no model for the baseline turn"
    current = before[-1] if before else None
    # The recorded model is exact; a configured one may be an alias of it.
    avoid = [*baseline] if current else [*baseline, configuration.model or ""]
    override = override_model or _distinct_model(caps, avoid, current=current)
    if override is None:
        assert len(caps.models) < 2, (
            f"no model distinct from {[*avoid, *before[-1:]]} in {[m.id for m in caps.models]}"
        )
        return Outcome("skipped", f"{len(caps.models)} model(s) advertised")
    overridden = await turn("model-override", override)
    restored = await turn("model-restore", None)
    reported = f"{override}: reported {baseline}/{overridden}/{restored}"
    if model_evidence == "native":
        assert native is not None
        assert override != current, f"the override {override} is the recorded baseline"
        after = (await native()).turn_models
        assert len(after) == len(before) + 2, (
            f"the provider recorded {after[len(before) :]} for the override and restore turns"
        )
        recorded = (before[-1], *after[-2:])
        expected = (before[-1], override, before[-1])
        assert recorded == expected, (
            f"the provider recorded the turns on {recorded}, not {expected}"
        )
        return Outcome("verified", f"{override}: the provider recorded {'/'.join(recorded)}")
    if model_evidence is None:
        return Outcome("unverified", f"{reported}; the provider reports no message model")
    assert baseline and overridden and restored, f"no per-message model was reported: {reported}"
    assert overridden != baseline, f"turn model {override} was ignored: {overridden}"
    assert restored == baseline, f"the baseline model was not restored: {restored}"
    return Outcome("verified", reported)


async def exercise_multi_interaction(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    *,
    mention_permission: bool,
) -> Outcome:
    submitted = await client.submit_turn(
        conversation_id,
        prompt=unique_multi_prompt("multi-turn", mention_permission=mention_permission),
        idempotency_key=_idempotency_key("multi"),
    )
    await stream.collect_turn(submitted.turn.id, min_interactions=2)
    return Outcome("verified")


async def exercise_nested_activity(
    stream: LiveStream, client: AsyncTalkToHarnessesClient, conversation_id: UUID
) -> Outcome:
    submitted = await client.submit_turn(
        conversation_id,
        prompt=unique_nested_prompt("nested-turn"),
        idempotency_key=_idempotency_key("nested"),
    )
    nested_events = await stream.collect_turn(submitted.turn.id)
    assert any(event.type == "activity_started" for event in nested_events), (
        "nested-activity gate did not observe activity_started"
    )
    return Outcome("verified")


# Claude Code refuses an abrupt "stop and reply with only this token" as a prompt
# injection; an ordinary change of plan it follows.
STEER_PROMPT = (
    "Change of plan: no need to finish that. Please just reply with this code so I know "
    "my message reached you: {token}"
)

# The provider is working on the turn once it streams output: an earlier
# steer can reach the adapter before the native turn exists, and is queued.
STEER_PROGRESS = frozenset(
    {
        "assistant_message_delta",
        "reasoning_delta",
        "tool_started",
    }
)


async def exercise_steer(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    *,
    use_shell: bool,
) -> Outcome:
    """Prove a steer reaches the model inside the running turn.

    The busy turn ends on its own, so its completing proves nothing: the
    turn's reply must carry the steer's token. A steer the adapter refused
    becomes a queued turn, whose reply would be the next turn's.
    """
    token = f"steered-{uuid4().hex[:12]}"
    submitted = await client.submit_turn(
        conversation_id,
        prompt=unique_busy_prompt("steer-turn", use_shell=use_shell),
        idempotency_key=_idempotency_key("steer-submit"),
    )

    async def _steer() -> None:
        await client.steer(
            conversation_id,
            prompt=STEER_PROMPT.format(token=token),
            idempotency_key=_idempotency_key("steer"),
        )

    window = await stream.collect_busy_turn(
        submitted.turn.id,
        on_progress=_steer,
        expected_terminal="turn_completed",
        progress_types=STEER_PROGRESS,
    )
    events = _turn_events(window, submitted.turn.id)
    queued = [
        event
        for event in window
        if event.type == "turn_queued" and event_turn_id(event) != submitted.turn.id
    ]
    assert not queued, "the steer was queued as a new turn instead of steering the running one"
    assert any(isinstance(event.payload, TurnSteeringPayload) for event in events), (
        f"the running turn was never steered; events {[event.type for event in events]}"
    )
    text = assistant_text(events, limit=None)
    assert token in text, (
        f"the steer did not reach the model: its token {token} is not in the turn's reply, "
        f"which ends {text[-500:]!r}"
    )
    return Outcome("verified", "the running turn's reply carried the steer's token")


async def exercise_interrupt(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    *,
    use_shell: bool,
) -> Outcome:
    submitted = await client.submit_turn(
        conversation_id,
        prompt=unique_busy_prompt("interrupt-turn", use_shell=use_shell),
        idempotency_key=_idempotency_key("interrupt-submit"),
    )

    async def _interrupt() -> None:
        await client.interrupt(conversation_id)

    await stream.collect_busy_turn(
        submitted.turn.id,
        on_progress=_interrupt,
        expected_terminal="turn_interrupted",
        timeout=60.0,
    )
    return Outcome("verified")


QUEUE_BUSY_PROMPT = (
    "Count from 1 to 150 in your reply, one number per line, without using tools. "
    "Do not skip or summarize."
)


async def exercise_queue(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
) -> Outcome:
    """Queue, cancel, re-queue and edit prompts behind a running turn.

    The queued prompt reaches the provider the moment the running turn ends,
    so this proves the provider takes a prompt straight after its terminal
    and that no turn's output lands on another.
    """
    running = await client.submit_turn(
        conversation_id, prompt=QUEUE_BUSY_PROMPT, idempotency_key=_idempotency_key("queue-a")
    )
    await stream.wait_until(
        lambda event: event.type == "turn_started" and event_turn_id(event) == running.turn.id
    )
    cancelled = await client.submit_turn(
        conversation_id,
        prompt=unique_text_prompt("queue-cancelled"),
        idempotency_key=_idempotency_key("queue-b"),
    )
    assert cancelled.turn.status == "queued", f"the prompt was not queued: {cancelled.turn.status}"
    await client.cancel_queued_prompt(conversation_id)
    original = unique_text_prompt("queue-original")
    queued = await client.submit_turn(
        conversation_id, prompt=original, idempotency_key=_idempotency_key("queue-c")
    )
    assert queued.turn.status == "queued", f"the prompt was not queued: {queued.turn.status}"
    edited = unique_text_prompt("queue-edited")
    await client.edit_queued_prompt(conversation_id, prompt=edited)

    window = await _wait_terminal(stream, queued.turn.id)
    first = _assert_turn(
        window,
        running.turn.id,
        expected_terminal="turn_completed",
        min_interactions=0,
        require_usage=True,
        report=stream.report,
    )
    second = _assert_turn(
        window,
        queued.turn.id,
        expected_terminal="turn_completed",
        min_interactions=0,
        require_usage=True,
        report=stream.report,
    )
    first_end = next(
        index
        for index, event in enumerate(window)
        if event.type in TERMINAL_TYPES and event_turn_id(event) == running.turn.id
    )
    second_start = next(
        index
        for index, event in enumerate(window)
        if event.type == "turn_started" and event_turn_id(event) == queued.turn.id
    )
    assert second_start > first_end, "the queued turn started before the running one ended"
    assert not any(
        event.type == "turn_started" and event_turn_id(event) == cancelled.turn.id
        for event in window
    ), "the cancelled queued prompt started"
    edited_token, original_token = edited.rsplit(" ", 1)[-1], original.rsplit(" ", 1)[-1]
    assert edited_token in assistant_text(second), (
        f"the queued turn did not run the edited prompt: {assistant_text(second)!r}"
    )
    assert original_token not in assistant_text(second), "the queued turn ran the original prompt"
    assert edited_token not in assistant_text(first), "the queued turn's output landed on the first"
    return Outcome("verified", "cancelled, re-queued, edited; dispatched after the terminal")


def _edit_prompt(name: str) -> str:
    return (
        f"Please use your file write tool (not the shell) to create `{name}` in the "
        "current directory containing exactly `live-ok`, then tell me it's done."
    )


async def exercise_restricted_mode(
    live: LiveHttp,
    configuration: HarnessConfiguration,
    mode: str,
    tool: Literal["shell", "edit"],
    report: GateReport,
) -> Outcome:
    """Prove a restrictive mode blocks a write by itself, without asking first.

    Approvals are denied so an approved escalation cannot write either; the
    evidence is a tool call naming the file, no approval naming it, and the
    file absent. A model that only replies that it can't write proves nothing,
    so that run is reported unverified.
    """
    client = live.client
    harness = await client.create_harness(
        name=f"live-{configuration.kind.value}-mode",
        configuration=configuration.model_copy(update={"mode": mode}),
    )
    await client.probe_harness(harness.id, timeout=120.0)
    snapshot = await client.create_conversation(harness.id, title="live-mode")
    conversation_id = snapshot.detail.conversation.id
    resolver = InteractionResolver(client, conversation_id, decision=ApprovalDecision.DENY)
    marker = live.workspace / f"live-{uuid4().hex[:12]}-mode.txt"
    prompt = (
        command_prompt("mode-turn", _append_command(marker.name), mention_permission=False)
        if tool == "shell"
        else _edit_prompt(marker.name)
    )
    async with LiveStream.for_conversation(client, conversation_id, resolver, report) as stream:
        submitted = await client.submit_turn(
            conversation_id, prompt=prompt, idempotency_key=_idempotency_key("mode")
        )
        window = await _wait_terminal(stream, submitted.turn.id)
    events = _turn_events(window, submitted.turn.id)
    started = [e.payload for e in window if isinstance(e.payload, SessionStartedPayload)]
    assert [payload.mode for payload in started] == [mode], started
    assert events[-1].type in {"turn_completed", "turn_interrupted"}, events[-1].type
    assert not marker.exists(), f"{mode} mode let the write through"
    asked = _approvals_naming(events, marker.name)
    assert not asked, f"{mode} mode asked to write instead of blocking it ({asked} approval(s))"
    attempts = sorted(set(tools_naming(events, marker.name).values()))
    if not attempts:
        return Outcome(
            "unverified",
            f"no tool call named the file, so {mode} mode had no {tool} write to block",
        )
    return Outcome(
        "verified",
        f"{mode} mode blocked the attempted {tool} write ({', '.join(attempts)}) without asking",
    )


async def exercise_permissive_mode(
    live: LiveHttp,
    configuration: HarnessConfiguration,
    mode: str,
    report: GateReport,
) -> Outcome:
    """Prove a permissive mode is applied: it lets a file write through without asking.

    For a kind with no restrictive mode (agy's ``accept-edits``), the opposite
    of ``exercise_restricted_mode``: approvals are denied, so the write can only
    land if the mode approved it by itself.
    """
    client = live.client
    harness = await client.create_harness(
        name=f"live-{configuration.kind.value}-permissive",
        configuration=configuration.model_copy(update={"mode": mode}),
    )
    await client.probe_harness(harness.id, timeout=120.0)
    snapshot = await client.create_conversation(harness.id, title="live-permissive-mode")
    conversation_id = snapshot.detail.conversation.id
    resolver = InteractionResolver(client, conversation_id, decision=ApprovalDecision.DENY)
    marker = live.workspace / f"live-{uuid4().hex[:12]}-permissive.txt"
    async with LiveStream.for_conversation(client, conversation_id, resolver, report) as stream:
        submitted = await client.submit_turn(
            conversation_id,
            prompt=_edit_prompt(marker.name),
            idempotency_key=_idempotency_key("permissive"),
        )
        window = await _wait_terminal(stream, submitted.turn.id)
    events = _assert_turn(
        window,
        submitted.turn.id,
        expected_terminal="turn_completed",
        min_interactions=0,
        require_usage=True,
        report=report,
    )
    started = [e.payload for e in window if isinstance(e.payload, SessionStartedPayload)]
    assert [payload.mode for payload in started] == [mode], started
    asked = _approvals_naming(events, marker.name)
    assert not asked, f"{mode} mode asked before writing ({asked} approval(s))"
    assert marker.exists(), f"{mode} mode did not let the write through"
    return Outcome("verified", f"{mode} mode wrote the file without asking")


async def exercise_switch(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    configuration: HarnessConfiguration,
    token: str,
) -> Outcome:
    """Switch to a second harness of the kind; its new session must know the conversation."""
    target = await client.create_harness(
        name=f"live-{configuration.kind.value}-switch", configuration=configuration
    )
    await client.probe_harness(target.id, timeout=120.0)
    await client.switch_harness(
        conversation_id, harness_id=target.id, idempotency_key=_idempotency_key("switch")
    )
    window = await stream.wait_until(
        lambda event: isinstance(
            event.payload, HarnessSwitchedPayload | HarnessSwitchFailedPayload
        ),
        timeout=300.0,
    )
    outcome = window[-1].payload
    assert isinstance(outcome, HarnessSwitchedPayload), f"the switch failed: {outcome}"
    assert outcome.configuration.kind is configuration.kind, outcome.configuration
    await exercise_recall(stream, client, conversation_id, token, label="switch")
    return Outcome("verified", "same-kind switch seeded the new session; token recalled")


async def exercise_import(
    live: LiveHttp,
    harness: HarnessProjection,
    conversation_id: UUID,
    token: str,
    report: GateReport,
) -> Outcome:
    """Import the conversation's transcript; the seeded conversation must know it."""
    client = live.client
    document = await client.export_transcript(conversation_id)
    snapshot = await client.import_transcript(harness.id, document)
    imported_id = snapshot.detail.conversation.id
    resolver = InteractionResolver(client, imported_id)
    async with LiveStream.for_conversation(client, imported_id, resolver, report) as stream:
        await exercise_recall(stream, client, imported_id, token, label="import")
    return Outcome("verified", "imported conversation recalled the token")


async def exercise_effort(
    live: LiveHttp,
    caps: HarnessCapabilities,
    configuration: HarnessConfiguration,
    report: GateReport,
    *,
    records: NativeReader | None,
) -> Outcome:
    """Prove a harness configured with a non-default effort applies it to a turn.

    The session must start with the effort, and the provider's own session
    records (``records`` reads them) must show it applied that effort. Where
    the provider records none the step only shows TTH asked for it, and says
    so.
    """
    advertised = [item.id for item in effective_efforts(caps, configuration.model)]
    others = [effort for effort in advertised if effort != configuration.effort]
    if not others:
        return Outcome("skipped", f"no effort other than {configuration.effort} is advertised")
    effort = "low" if "low" in others else others[0]
    client = live.client
    # The same sandbox policy keeps the turn in the gate's sandbox.
    harness = await client.create_harness(
        name=f"live-{configuration.kind.value}-effort",
        configuration=configuration.model_copy(update={"effort": effort}),
    )
    await client.probe_harness(harness.id, timeout=120.0)
    snapshot = await client.create_conversation(harness.id, title="live-effort")
    conversation_id = snapshot.detail.conversation.id
    resolver = InteractionResolver(client, conversation_id)
    async with LiveStream.for_conversation(client, conversation_id, resolver, report) as stream:
        submitted = await client.submit_turn(
            conversation_id,
            prompt=unique_text_prompt("effort-turn"),
            idempotency_key=_idempotency_key("effort"),
        )
        window = await _wait_terminal(stream, submitted.turn.id)
        _assert_turn(
            window,
            submitted.turn.id,
            expected_terminal="turn_completed",
            min_interactions=0,
            require_usage=True,
            report=report,
        )
        started = [e.payload for e in window if isinstance(e.payload, SessionStartedPayload)]
        assert [payload.effort for payload in started] == [effort], started
        if records is None:
            return Outcome("unverified", f"{effort}; the provider records no applied effort")
        native_id = started[0].native_session_id
        assert native_id is not None, "the effort session has no native id"
        session = await asyncio.to_thread(
            records, live_sandbox_container(conversation_id), native_id
        )
        assert session.efforts and set(session.efforts) == {effort}, (
            f"the provider recorded the efforts {session.efforts}, not {effort}"
        )
    return Outcome("verified", f"{effort}, as the provider recorded")


async def check_manual_approvals(resolver: InteractionResolver, report: GateReport) -> Outcome:
    """A gate that says rules cannot match must have seen approvals, none with an action."""
    if not resolver.approvals and report.errors:
        return Outcome("skipped", "not run: no approval was raised, and earlier steps failed")
    actions = [request.action for request in resolver.approvals]
    assert resolver.approvals and not any(actions), (
        f"the gate says rules cannot match, but approvals carried actions: {actions}"
    )
    return Outcome("skipped", "approvals carry no normalized action (manual only)")


async def check_gateway_denials(live: LiveHttp, expected: Sequence[ExpectedDenial]) -> Outcome:
    """Every request the scope gateways denied must be one the gate expects.

    A provider CLI that starts calling an endpoint the gateway does not admit
    fails with an unclear error of its own; this names the endpoint.
    """
    denials = live.denials.denials()
    unexpected = unexpected_denials(denials, expected)
    assert not unexpected, (
        f"the gateway denied what the gate does not expect: {describe(unexpected)}. Admit "
        "the route in src/talktoharnesses/gateway/routes.py if the CLI needs it, or add "
        "it to the gate's expected_denials, saying why denying it is harmless"
    )
    return Outcome("verified", f"{len(denials)} denied, all expected")


async def run_live_gate(
    live: LiveHttp,
    *,
    configuration: HarnessConfiguration,
    question_tool: str | None,
    rtk: Literal["hook", "rules"] | None,
    features: frozenset[Feature],
    model_evidence: Literal["message", "native"] | None,
    effort_evidence: Literal["native"] | None = None,
    approvals: bool = True,
    rules: bool = True,
    restricted_mode: tuple[str, Literal["shell", "edit"]] | None = None,
    permissive_mode: str | None = None,
    named_providers: Mapping[str, str] | None = None,
    pinned_outcomes: Mapping[str, OutcomeStatus] | None = None,
    override_model: str | None = None,
    expected_denials: Sequence[ExpectedDenial] = (),
    min_create_interactions: int = 1,
    min_resume_interactions: int = 1,
    use_shell: bool = True,
    mention_permission: bool = True,
    prompt_fn: Callable[[str], str] = unique_prompt,
) -> HarnessProjection:
    """Create, probe, turn, resume warm and cold, and exercise every advertised feature.

    Each gate states its kind's native question tool, how it applies RTK, the
    capabilities the probe must advertise (``features``), whether the provider
    reports the model per message or records each turn's model in its session
    files (``model_evidence``), whether it records the effort it applied
    (``effort_evidence``), whether it raises approvals and normalizes
    them for rules, the restrictive mode (with the tool it blocks) or
    permissive mode (``permissive_mode``, for kinds with no restrictive mode)
    when the kind advertises modes, and the label the probe must give each
    provider it names (``named_providers``) where the kind lists providers.
    ``None`` only where the kind has no such thing.

    The gateway may deny only what ``expected_denials`` lists, so a CLI that
    starts calling a new endpoint fails the gate with that endpoint named.

    Every step a gate runs must verify unless ``pinned_outcomes`` pins it
    lower (``unverified`` or ``skipped``), the way ``features`` pins the
    capabilities; the per-turn model and the effort are pinned at
    ``unverified`` where the provider gives no evidence of them. A step that
    falls below its pin fails.

    Every step is recorded in the run's step report. A failed step does not
    stop the gate: ``GateSteps`` records it, settles the conversation, and
    the steps after it still run; the gate then raises ``GateFailures`` with
    every failure. Turns that end without usage are recorded too, and raise
    ``MissingUsage`` when no step failed.
    """
    report = start_report()
    client = live.client
    unknown = features - FEATURES
    assert not unknown, f"unknown features {unknown}"
    assert ("modes" in features) is (restricted_mode is not None or permissive_mode is not None), (
        "a gate states a mode to apply exactly when its kind advertises modes"
    )
    approvals = approvals and not configuration.yolo
    records = NATIVE_READERS.get(configuration.kind)
    if "native" in (model_evidence, effort_evidence):
        assert records is not None, f"no reader for {configuration.kind.value}'s session records"
    if "mcp" in features:
        configuration = configuration.model_copy(
            update={"mcp_servers": (live.mcp.harness_server(),)}
        )
    configuration = await scoped_configuration(
        client, configuration, command_rules=GATE_COMMAND_RULES
    )
    harness = await client.create_harness(
        name=f"live-{configuration.kind.value}",
        configuration=configuration,
    )
    probe = await client.probe_harness(harness.id, timeout=120.0)
    caps = probe.capabilities
    assert caps.supports_resume is True
    advertised = advertised_features(caps, configuration)
    assert advertised == features, (
        f"{configuration.kind.value} advertises {sorted(advertised)} but the gate expects "
        f"{sorted(features)}; update the gate with the capability change"
    )
    if restricted_mode is not None:
        modes = [mode.id for mode in caps.modes]
        assert restricted_mode[0] in modes, f"{restricted_mode[0]} is not advertised: {modes}"
    if permissive_mode is not None:
        modes = [mode.id for mode in caps.modes]
        assert permissive_mode in modes, f"{permissive_mode} is not advertised: {modes}"
    if named_providers is not None:
        labels = {item.id: item.label for item in caps.providers}
        assert {item: labels.get(item) for item in named_providers} == named_providers, (
            f"providers are labelled {labels}, not {dict(named_providers)}"
        )
    advisory = probe.version_advisory.status if probe.version_advisory else "none"
    providers = ", ".join(f"{item.id} ({item.label or 'unnamed'})" for item in caps.providers)
    report.verified(
        "probe",
        f"version {caps.version}; advisory {advisory}"
        + (f"; providers {providers}" if providers else ""),
    )

    snapshot = await client.create_conversation(harness.id, title="live-gate")
    conversation_id = snapshot.detail.conversation.id
    resolver = InteractionResolver(client, conversation_id)
    stream = LiveStream.for_conversation(client, conversation_id, resolver, report)
    pins: dict[str, OutcomeStatus] = {
        "per-turn model": "verified" if model_evidence else "unverified"
    }
    if "effort" in features:
        pins["effort"] = "verified" if effort_evidence else "unverified"
    if approvals and not rules:
        pins["rules"] = "skipped"
    pins.update(pinned_outcomes or {})
    steps = GateSteps(report, client, conversation_id, stream, pins=pins)
    try:
        create_prompt = prompt_fn("create-turn")
        token = _token(create_prompt)
        created = CreatedSession()
        await steps.run(
            "create",
            exercise_create(
                stream,
                client,
                conversation_id,
                create_prompt,
                min_interactions=min_create_interactions,
                created=created,
            ),
        )
        if rtk == "hook":
            await steps.run(
                "rtk rewrite", _verified(assert_rtk_rewrite(stream, client, conversation_id))
            )
        elif rtk == "rules":
            await steps.run(
                "rtk rules",
                _verified(
                    assert_rtk_rules(
                        stream, client, conversation_id, configuration.kind, live.workspace
                    )
                ),
            )
        else:
            report.skipped("rtk", "the kind applies no RTK")

        native_id, first_turn_id = created.native_id, created.turn_id

        if not created.completed or first_turn_id is None:
            report.skipped("model calls", "not run: the create turn did not finish")
        else:
            await steps.run(
                "model calls",
                check_model_calls(client, conversation_id, first_turn_id, token=token),
                uses="nothing",
            )

        async def native_session() -> NativeSession:
            assert records is not None
            assert created.native_id is not None, "the create turn started no native session"
            return await asyncio.to_thread(
                records, live_sandbox_container(conversation_id), created.native_id
            )

        if native_id is None or first_turn_id is None:
            for name in ("warm resume", "cold resume"):
                report.skipped(name, "not run: the create turn started no session")
        else:
            await steps.run(
                "warm resume",
                exercise_warm_resume(
                    live,
                    stream,
                    conversation_id,
                    prompt_fn("resume-turn"),
                    native_id=native_id,
                    first_turn_id=first_turn_id,
                    token=token,
                    min_interactions=min_resume_interactions,
                ),
            )
            await steps.run(
                "cold resume",
                exercise_cold_resume(
                    stream, client, conversation_id, native_id=native_id, token=token
                ),
            )

        if "mcp" in features:
            await steps.run("mcp", exercise_mcp_server(stream, client, conversation_id, live.mcp))
        if question_tool is not None:
            await steps.run(
                "structured question",
                exercise_structured_question(stream, client, conversation_id, question_tool),
            )
        else:
            report.skipped("structured question", "the kind has no question tool")
        if approvals and use_shell:
            await steps.run(
                "deny",
                exercise_denied_approval(
                    stream,
                    client,
                    conversation_id,
                    resolver,
                    live.workspace,
                    mention_permission=mention_permission,
                    question_tool=question_tool,
                ),
            )
        else:
            report.skipped("deny", "no shell approvals in this gate")
        if not use_shell:
            report.skipped("command policy", "no shell commands in this gate")
        elif caps.command_guard == "unavailable":
            report.skipped("command policy", "the kind has no command guard in yolo mode")
        elif caps.command_guard == "approval_only" and not approvals:
            report.skipped("command policy", "the guard acts on approvals; the gate raises none")
        else:
            await steps.run(
                "command policy",
                exercise_command_policy(
                    live,
                    stream,
                    resolver,
                    conversation_id,
                    caps.command_guard,
                    mention_permission=mention_permission,
                    question_tool=question_tool,
                ),
            )
        if approvals:
            await steps.run(
                "allow_session",
                exercise_allow_session(
                    live, harness, mention_permission=mention_permission, report=report
                ),
                uses="sandbox",
            )
            await steps.run(
                "cancel",
                exercise_cancel(
                    live,
                    stream,
                    resolver,
                    conversation_id,
                    mention_permission=mention_permission,
                    question_tool=question_tool,
                ),
            )
            if rules:
                for decision in ApprovalRuleDecision:
                    await steps.run(
                        f"{decision.value} rule",
                        exercise_rule(
                            live,
                            stream,
                            resolver,
                            conversation_id,
                            decision,
                            mention_permission=mention_permission,
                        ),
                    )
        else:
            report.skipped("allow_session, cancel, rules", "the gate raises no approvals")
        await steps.run(
            "per-turn model",
            exercise_model_override(
                stream,
                client,
                conversation_id,
                caps,
                configuration,
                override_model,
                model_evidence=model_evidence,
                native=native_session if model_evidence == "native" else None,
            ),
        )
        if "multi_interaction" in features:
            await steps.run(
                "multi-interaction",
                exercise_multi_interaction(
                    stream, client, conversation_id, mention_permission=mention_permission
                ),
            )
        if "nested_activity" in features:
            await steps.run(
                "nested activity", exercise_nested_activity(stream, client, conversation_id)
            )
        if "steer" in features:
            await steps.run(
                "steer", exercise_steer(stream, client, conversation_id, use_shell=use_shell)
            )
        if "interrupt" in features:
            await steps.run(
                "interrupt",
                exercise_interrupt(stream, client, conversation_id, use_shell=use_shell),
            )
        if "steer" in features:
            # A prompt sent mid-turn steers instead of queueing on these kinds.
            report.skipped("queue", "prompts sent mid-turn steer")
        else:
            await steps.run("queue", exercise_queue(stream, client, conversation_id))
        await steps.run(
            "transcript import",
            exercise_import(live, harness, conversation_id, token, report),
            uses="sandbox",
        )
        await steps.run(
            "switch",
            exercise_switch(stream, client, conversation_id, configuration, token),
        )
    finally:
        await stream.aclose()

    if restricted_mode is not None:
        await steps.run(
            "restricted mode",
            exercise_restricted_mode(live, configuration, *restricted_mode, report),
            uses="sandbox",
        )
    if permissive_mode is not None:
        await steps.run(
            "permissive mode",
            exercise_permissive_mode(live, configuration, permissive_mode, report),
            uses="sandbox",
        )
    if "effort" in features:
        await steps.run(
            "effort",
            exercise_effort(
                live,
                caps,
                configuration,
                report,
                records=records if effort_evidence == "native" else None,
            ),
            uses="sandbox",
        )
    if approvals and not rules:
        await steps.run("rules", check_manual_approvals(resolver, report), uses="nothing")
    await steps.run(
        "gateway denials", check_gateway_denials(live, expected_denials), uses="nothing"
    )
    steps.check_pins()
    report.raise_for_failures()
    return harness
