"""The shared provider live gate: create, resume, and every advertised feature over HTTP.

``run_live_gate`` drives one harness through the official client and records
each step in a ``GateReport`` (see tests/live/report.py), so a passing run
says which steps it proved, ran without proof, or skipped.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal, get_args
from uuid import UUID, uuid4

from tests.live.fake_mcp import SERVER_NAME, TOOL_NAME, FakeMcpServer
from tests.live.helpers import (
    LIVE_CONTAINER_ENV,
    TERMINAL_TYPES,
    InteractionResolver,
    LiveHttp,
    LiveStream,
    _assert_turn,
    _idempotency_key,
    assert_rtk_rewrite,
    assert_rtk_rules,
    assistant_text,
    close_stream,
    scoped_configuration,
    unique_busy_prompt,
    unique_multi_prompt,
    unique_nested_prompt,
    unique_prompt,
    unique_text_prompt,
)
from tests.live.report import GateReport, start_report

from talktoharnesses.client import AsyncTalkToHarnessesClient
from talktoharnesses.domain.enums import ApprovalDecision, ApprovalRuleDecision, ToolOutcome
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
    ToolRequestedPayload,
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
) -> str:
    for event in events:
        if isinstance(event.payload, payload_type) and event.payload.native_session_id:
            return event.payload.native_session_id
    raise AssertionError(f"missing {payload_type.__name__} native_session_id")


def _turn_events(window: Sequence[ConversationEvent], turn_id: UUID) -> list[ConversationEvent]:
    return [event for event in window if event_turn_id(event) == turn_id]


async def _wait_terminal(
    stream: LiveStream, turn_id: UUID, *, timeout: float = 180.0
) -> list[ConversationEvent]:
    return await stream.wait_until(
        lambda event: event.type in TERMINAL_TYPES and event_turn_id(event) == turn_id,
        timeout=timeout,
    )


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
    report: GateReport,
) -> None:
    """Release the sandbox (containers go, volumes stay) and resume natively from the volumes."""
    container = os.environ[LIVE_CONTAINER_ENV]
    await client.close_runtime(conversation_id, release_sandbox=True)
    assert not await asyncio.to_thread(_container_exists, container), (
        f"release_sandbox left the sandbox container {container} running"
    )
    window = await exercise_recall(stream, client, conversation_id, token, label="cold-resume")
    assert any(event.type == "session_closed" for event in window), (
        "the sandbox release did not close the session"
    )
    assert _session_native_id(window, SessionResumedPayload) == native_id
    assert not any(event.type == "session_started" for event in window), (
        "the cold resume started a new session instead of resuming"
    )
    report.verified("cold resume", "sandbox released; same native session recalled the token")


MCP_PROMPT = (
    "Call the `{tool}` tool of the `{server}` MCP server exactly once with token "
    "`{token}`. Do not use any other tool and do not reply before calling it."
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
) -> None:
    """Prove the harness calls an attached MCP server through the sandbox relay."""
    token = uuid4().hex[:12]
    submitted = await client.submit_turn(
        conversation_id,
        prompt=MCP_PROMPT.format(tool=TOOL_NAME, server=SERVER_NAME, token=token),
        idempotency_key=_idempotency_key("mcp"),
    )
    events = await stream.collect_turn(submitted.turn.id)
    tool_names = [
        event.payload.tool_name
        for event in events
        if isinstance(event.payload, ToolRequestedPayload)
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


async def exercise_structured_question(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    question_tool: str,
) -> None:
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
    assert picked.lower() in assistant_text(events).lower(), (
        f"the answer {picked!r} did not reach the model; assistant text {assistant_text(events)!r}"
    )


async def exercise_denied_approval(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    resolver: InteractionResolver,
    workspace: Path,
    *,
    mention_permission: bool,
) -> None:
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
    _assert_no_successful_tool(events, marker.name, "denied")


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
    events: Sequence[ConversationEvent], marker_name: str, outcome: str
) -> None:
    command_tools = tools_naming(events, marker_name)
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
) -> None:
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
    items = client.stream_conversation_events(conversation_id)
    resolver = InteractionResolver(client, conversation_id, prefer=ApprovalDecision.ALLOW_SESSION)
    stream = LiveStream(items, resolver, report)
    try:
        first = await client.submit_turn(
            conversation_id, prompt=prompt, idempotency_key=_idempotency_key("session-1")
        )
        await stream.collect_turn(first.turn.id, min_interactions=1)
        granted = [d for _, d in resolver.resolved if d is ApprovalDecision.ALLOW_SESSION]
        if not granted:
            report.skipped("allow_session", "the approval did not offer allow_session")
            return
        assert marker.exists(), "the command granted for the session did not run"
        again = await client.submit_turn(
            conversation_id,
            prompt=f"Please run the same command once more now, exactly as before. {prompt}",
            idempotency_key=_idempotency_key("session-2"),
        )
        events = await stream.collect_turn(again.turn.id)
    finally:
        await close_stream(items)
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
    items = client.stream_conversation_events(other_id)
    other = LiveStream(items, InteractionResolver(client, other_id), report)
    try:
        leak = await client.submit_turn(
            other_id, prompt=prompt, idempotency_key=_idempotency_key("session-leak")
        )
        await other.collect_turn(leak.turn.id, min_interactions=1)
    finally:
        await close_stream(items)
    report.verified("allow_session", "second run not asked; a new conversation asked again")


async def exercise_cancel(
    live: LiveHttp,
    stream: LiveStream,
    resolver: InteractionResolver,
    conversation_id: UUID,
    *,
    mention_permission: bool,
    report: GateReport,
) -> None:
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
        report.skipped("cancel", f"the approval did not offer cancel; offered {offered}")
        return
    assert events[-1].type == "turn_interrupted", (
        f"a cancelled approval ended the turn with {events[-1].type}"
    )
    assert not marker.exists(), "the cancelled command ran anyway"
    _assert_no_successful_tool(events, marker.name, "cancelled")
    report.verified("cancel", "command blocked; turn interrupted")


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
    report: GateReport,
) -> None:
    """Answer an approval with a rule, then prove the rule resolves the same request itself."""
    client = live.client
    marker = live.workspace / f"live-{uuid4().hex[:12]}-rule-{decision.value}.txt"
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
    if not decision_offered(resolver.approvals[before:], immediate, f"{decision.value} rule"):
        report.skipped(f"{decision.value} rule", f"the approval does not offer {immediate.value}")
        return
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
            actions = [request.action for request in resolver.approvals[held:]]
            raise AssertionError(
                f"the {decision.value} rule resolved nothing; held approvals' actions {actions}"
            ) from None
    finally:
        resolver.hold = False
    events = _turn_events(window, again.turn.id)
    resolutions = [
        event.payload for event in events if isinstance(event.payload, InteractionResolvedPayload)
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
    report.verified(f"{decision.value} rule", "second run resolved automatically and audited")


def _reported_models(events: Sequence[ConversationEvent]) -> list[str]:
    return [
        event.payload.model
        for event in events
        if isinstance(event.payload, AssistantMessageCompletedPayload) and event.payload.model
    ]


def _distinct_model(caps: HarnessCapabilities, avoid: Sequence[str]) -> str | None:
    """An advertised model id unlike every id or reported name in ``avoid``.

    With nothing to avoid the current model is unknown; providers list their
    default first, so the first model is skipped.
    """
    lowered = [name.lower() for name in avoid if name]
    for model in caps.models if lowered else caps.models[1:]:
        # Selector suffixes such as ``opus[1m]`` name the same model.
        candidate = model.id.lower().partition("[")[0]
        if candidate in {"", "default"}:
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
    model_evidence: Literal["message"] | None,
    report: GateReport,
) -> None:
    """Prove a per-turn model applies to its turn and the next turn restores the baseline.

    With ``model_evidence="message"`` the provider reports which model wrote
    each message and the reports must show the switch and the restore;
    otherwise the turns only have to complete, and the step says so.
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
    override = override_model or _distinct_model(caps, [*baseline, configuration.model or ""])
    if override is None:
        assert len(caps.models) < 2, f"no model distinct from {baseline} in {caps.models}"
        report.skipped("per-turn model", f"{len(caps.models)} model(s) advertised")
        return
    overridden = await turn("model-override", override)
    restored = await turn("model-restore", None)
    reported = f"{override}: reported {baseline}/{overridden}/{restored}"
    if model_evidence is None:
        report.unverified("per-turn model", f"{reported}; the provider reports no message model")
        return
    assert baseline and overridden and restored, f"no per-message model was reported: {reported}"
    assert overridden != baseline, f"turn model {override} was ignored: {overridden}"
    assert restored == baseline, f"the baseline model was not restored: {restored}"
    report.verified("per-turn model", reported)


async def exercise_advertised_features(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    features: frozenset[Feature],
    *,
    use_shell: bool,
    mention_permission: bool,
    report: GateReport,
) -> None:
    """Prove each advertised turn-level capability."""
    if "multi_interaction" in features:
        submitted = await client.submit_turn(
            conversation_id,
            prompt=unique_multi_prompt(
                "multi-turn",
                mention_permission=mention_permission,
            ),
            idempotency_key=_idempotency_key("multi"),
        )
        await stream.collect_turn(submitted.turn.id, min_interactions=2)
        report.verified("multi-interaction")

    if "nested_activity" in features:
        submitted = await client.submit_turn(
            conversation_id,
            prompt=unique_nested_prompt("nested-turn"),
            idempotency_key=_idempotency_key("nested"),
        )
        nested_events = await stream.collect_turn(submitted.turn.id)
        assert any(event.type == "activity_started" for event in nested_events), (
            "nested-activity gate did not observe activity_started"
        )
        report.verified("nested activity")

    if "steer" in features:
        submitted = await client.submit_turn(
            conversation_id,
            prompt=unique_busy_prompt("steer-turn", use_shell=use_shell),
            idempotency_key=_idempotency_key("steer-submit"),
        )

        async def _steer() -> None:
            await client.steer(
                conversation_id,
                prompt="Stop waiting and reply with the single word done.",
                idempotency_key=_idempotency_key("steer"),
            )

        await stream.collect_busy_turn(
            submitted.turn.id,
            on_progress=_steer,
            expected_terminal="turn_completed",
        )
        report.verified("steer")

    if "interrupt" in features:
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
        report.verified("interrupt")


QUEUE_BUSY_PROMPT = (
    "Count from 1 to 150 in your reply, one number per line, without using tools. "
    "Do not skip or summarize."
)


async def exercise_queue(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    *,
    report: GateReport,
) -> None:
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
        report=report,
    )
    second = _assert_turn(
        window,
        queued.turn.id,
        expected_terminal="turn_completed",
        min_interactions=0,
        require_usage=True,
        report=report,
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
    report.verified("queue", "cancelled, re-queued, edited; dispatched after the terminal")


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
) -> None:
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
    items = client.stream_conversation_events(conversation_id)
    resolver = InteractionResolver(client, conversation_id, decision=ApprovalDecision.DENY)
    stream = LiveStream(items, resolver, report)
    marker = live.workspace / f"live-{uuid4().hex[:12]}-mode.txt"
    prompt = (
        command_prompt("mode-turn", _append_command(marker.name), mention_permission=False)
        if tool == "shell"
        else _edit_prompt(marker.name)
    )
    try:
        submitted = await client.submit_turn(
            conversation_id, prompt=prompt, idempotency_key=_idempotency_key("mode")
        )
        window = await _wait_terminal(stream, submitted.turn.id)
    finally:
        await close_stream(items)
    events = _turn_events(window, submitted.turn.id)
    started = [e.payload for e in window if isinstance(e.payload, SessionStartedPayload)]
    assert [payload.mode for payload in started] == [mode], started
    assert events[-1].type in {"turn_completed", "turn_interrupted"}, events[-1].type
    assert not marker.exists(), f"{mode} mode let the write through"
    asked = _approvals_naming(events, marker.name)
    assert not asked, f"{mode} mode asked to write instead of blocking it ({asked} approval(s))"
    attempts = sorted(set(tools_naming(events, marker.name).values()))
    if not attempts:
        report.unverified(
            "restricted mode",
            f"no tool call named the file, so {mode} mode had no {tool} write to block",
        )
        return
    report.verified(
        "restricted mode",
        f"{mode} mode blocked the attempted {tool} write ({', '.join(attempts)}) without asking",
    )


async def exercise_switch(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    configuration: HarnessConfiguration,
    token: str,
    report: GateReport,
) -> None:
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
    report.verified("switch", "same-kind switch seeded the new session; token recalled")


async def exercise_import(
    live: LiveHttp,
    harness: HarnessProjection,
    conversation_id: UUID,
    token: str,
    report: GateReport,
) -> None:
    """Import the conversation's transcript; the seeded conversation must know it."""
    client = live.client
    document = await client.export_transcript(conversation_id)
    snapshot = await client.import_transcript(harness.id, document)
    imported_id = snapshot.detail.conversation.id
    items = client.stream_conversation_events(imported_id)
    stream = LiveStream(items, InteractionResolver(client, imported_id), report)
    try:
        await exercise_recall(stream, client, imported_id, token, label="import")
    finally:
        await close_stream(items)
    report.verified("transcript import", "imported conversation recalled the token")


async def exercise_effort(
    live: LiveHttp,
    caps: HarnessCapabilities,
    configuration: HarnessConfiguration,
    report: GateReport,
) -> None:
    """Prove a harness configured with a non-default effort starts and completes a turn."""
    advertised = [item.id for item in effective_efforts(caps, configuration.model)]
    others = [effort for effort in advertised if effort != configuration.effort]
    if not others:
        report.skipped("effort", f"no effort other than {configuration.effort} is advertised")
        return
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
    items = client.stream_conversation_events(conversation_id)
    stream = LiveStream(items, InteractionResolver(client, conversation_id), report)
    try:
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
    finally:
        await close_stream(items)
    report.verified("effort", effort)


async def run_live_gate(
    live: LiveHttp,
    *,
    configuration: HarnessConfiguration,
    question_tool: str | None,
    rtk: Literal["hook", "rules"] | None,
    features: frozenset[Feature],
    model_evidence: Literal["message"] | None,
    approvals: bool = True,
    rules: bool = True,
    restricted_mode: tuple[str, Literal["shell", "edit"]] | None = None,
    override_model: str | None = None,
    min_create_interactions: int = 1,
    min_resume_interactions: int = 1,
    use_shell: bool = True,
    mention_permission: bool = True,
    prompt_fn: Callable[[str], str] = unique_prompt,
) -> HarnessProjection:
    """Create, probe, turn, resume warm and cold, and exercise every advertised feature.

    Each gate states its kind's native question tool, how it applies RTK, the
    capabilities the probe must advertise (``features``), whether the provider
    reports the model per message, whether it raises approvals and normalizes
    them for rules, and the restrictive mode (with the tool it blocks) when
    the kind advertises modes. ``None`` only where the kind has no such thing.

    Every step is recorded in the run's step report. Turns that end without
    usage are recorded too, and the gate raises ``MissingUsage`` once all
    other steps passed.
    """
    report = start_report()
    client = live.client
    unknown = features - FEATURES
    assert not unknown, f"unknown features {unknown}"
    assert ("modes" in features) is (restricted_mode is not None), (
        "a gate states a restrictive mode exactly when its kind advertises modes"
    )
    approvals = approvals and not configuration.yolo
    if "mcp" in features:
        configuration = configuration.model_copy(
            update={"mcp_servers": (live.mcp.harness_server(),)}
        )
    configuration = await scoped_configuration(client, configuration)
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
    advisory = probe.version_advisory.status if probe.version_advisory else "none"
    report.verified("probe", f"version {caps.version}; advisory {advisory}")

    snapshot = await client.create_conversation(harness.id, title="live-gate")
    conversation_id = snapshot.detail.conversation.id
    items = client.stream_conversation_events(conversation_id)
    resolver = InteractionResolver(client, conversation_id)
    stream = LiveStream(items, resolver, report)
    try:
        create_prompt = prompt_fn("create-turn")
        token = _token(create_prompt)
        created = await client.submit_turn(
            conversation_id,
            prompt=create_prompt,
            idempotency_key=_idempotency_key("create"),
        )
        first_window = await _wait_terminal(stream, created.turn.id)
        _assert_turn(
            first_window,
            created.turn.id,
            expected_terminal="turn_completed",
            min_interactions=min_create_interactions,
            require_usage=True,
            report=report,
        )
        first_native = _session_native_id(first_window, SessionStartedPayload)
        report.verified("create")
        if rtk == "hook":
            await assert_rtk_rewrite(stream, client, conversation_id)
            report.verified("rtk rewrite")
        elif rtk == "rules":
            await assert_rtk_rules(
                stream, client, conversation_id, configuration.kind, live.workspace
            )
            report.verified("rtk rules")
        else:
            report.skipped("rtk", "the kind applies no RTK")

        await live.close_runtime(conversation_id)
        resumed_turn = await client.submit_turn(
            conversation_id,
            prompt=prompt_fn("resume-turn"),
            idempotency_key=_idempotency_key("resume"),
        )
        resume_window = await _wait_terminal(stream, resumed_turn.turn.id)
        assert any(event.type == "session_closed" for event in resume_window), (
            "runtime close did not produce session_closed before resume"
        )
        _assert_turn(
            resume_window,
            resumed_turn.turn.id,
            expected_terminal="turn_completed",
            min_interactions=min_resume_interactions,
            require_usage=True,
            report=report,
        )
        resumed_native = _session_native_id(resume_window, SessionResumedPayload)
        assert resumed_native == first_native
        assert not any(event.type == "session_started" for event in resume_window), (
            "resume spawned a new session instead of session_resumed"
        )
        replayed = [
            event
            for event in resume_window
            if event.type in TERMINAL_TYPES and event_turn_id(event) == created.turn.id
        ]
        assert not replayed, "first turn terminal was replayed after resume"
        await exercise_recall(stream, client, conversation_id, token, label="warm-resume")
        report.verified("warm resume", "same native session recalled the token")
        await exercise_cold_resume(
            stream, client, conversation_id, native_id=first_native, token=token, report=report
        )

        if "mcp" in features:
            await exercise_mcp_server(stream, client, conversation_id, live.mcp)
            report.verified("mcp")
        if question_tool is not None:
            await exercise_structured_question(stream, client, conversation_id, question_tool)
            report.verified("structured question", question_tool)
        else:
            report.skipped("structured question", "the kind has no question tool")
        if approvals and use_shell:
            await exercise_denied_approval(
                stream,
                client,
                conversation_id,
                resolver,
                live.workspace,
                mention_permission=mention_permission,
            )
            report.verified("deny")
        else:
            report.skipped("deny", "no shell approvals in this gate")
        if approvals:
            await exercise_allow_session(
                live, harness, mention_permission=mention_permission, report=report
            )
            await exercise_cancel(
                live,
                stream,
                resolver,
                conversation_id,
                mention_permission=mention_permission,
                report=report,
            )
            if rules:
                for decision in ApprovalRuleDecision:
                    await exercise_rule(
                        live,
                        stream,
                        resolver,
                        conversation_id,
                        decision,
                        mention_permission=mention_permission,
                        report=report,
                    )
        else:
            report.skipped("allow_session, cancel, rules", "the gate raises no approvals")
        await exercise_model_override(
            stream,
            client,
            conversation_id,
            caps,
            configuration,
            override_model,
            model_evidence=model_evidence,
            report=report,
        )
        await exercise_advertised_features(
            stream,
            client,
            conversation_id,
            features,
            use_shell=use_shell,
            mention_permission=mention_permission,
            report=report,
        )
        if "steer" in features:
            # A prompt sent mid-turn steers instead of queueing on these kinds.
            report.skipped("queue", "prompts sent mid-turn steer")
        else:
            await exercise_queue(stream, client, conversation_id, report=report)
        await exercise_import(live, harness, conversation_id, token, report)
        await exercise_switch(stream, client, conversation_id, configuration, token, report)
    finally:
        await close_stream(items)

    if restricted_mode is not None:
        await exercise_restricted_mode(live, configuration, *restricted_mode, report)
    if "effort" in features:
        await exercise_effort(live, caps, configuration, report)
    if approvals and not rules:
        actions = [request.action for request in resolver.approvals]
        assert resolver.approvals and not any(actions), (
            f"the gate says rules cannot match, but approvals carried actions: {actions}"
        )
        report.skipped("rules", "approvals carry no normalized action (manual only)")
    report.raise_missing_usage()
    return harness
