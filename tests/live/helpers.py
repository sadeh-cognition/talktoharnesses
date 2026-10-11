"""Shared helpers for opt-in live create/resume/feature gates over HTTP."""

from __future__ import annotations

import asyncio
import os
import subprocess
from collections.abc import AsyncIterator, Awaitable, Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import pytest
from tests.live.fake_mcp import SERVER_NAME, TOOL_NAME, FakeMcpServer
from tth_types.sandbox import SandboxPolicy, SaveSandboxPolicy

from talktoharnesses.client import APIError, AsyncTalkToHarnessesClient, ConversationStreamItem
from talktoharnesses.domain.enums import ApprovalDecision, HarnessKind, ToolOutcome
from talktoharnesses.domain.events import (
    AssistantMessageCompletedPayload,
    ConversationEvent,
    InteractionRequestedPayload,
    SessionResumedPayload,
    SessionStartedPayload,
    ToolCompletedPayload,
    ToolRequestedPayload,
    UsageUpdatedPayload,
    event_turn_id,
)
from talktoharnesses.domain.models import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessProbeProjection,
    HarnessProjection,
)
from talktoharnesses.providers.effort import effective_efforts
from talktoharnesses.remote.isolated_sandbox import IsolatedSandbox
from talktoharnesses.remote.sandbox_rtk import RTK_INIT_SPECS
from talktoharnesses.remote.scoped_sandboxes import ScopedSandboxManager

TERMINAL_TYPES = frozenset(
    {"turn_completed", "turn_failed", "turn_interrupted", "turn_outcome_unknown"}
)


@dataclass(frozen=True)
class LiveHttp:
    client: AsyncTalkToHarnessesClient
    workspace: Path
    close_runtime: Callable[[UUID], Awaitable[None]]
    # A loopback MCP server the gate attaches to kinds that support MCP.
    mcp: FakeMcpServer


@contextmanager
def isolated_sandbox_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    kind: HarnessKind,
    auth_environment_variable: str,
    default_auth_path: Path,
    credential_environment_variable: str | None = None,
) -> Generator[None]:
    auth_file = os.environ.get(auth_environment_variable)
    if auth_file is None:
        home = os.environ.get("HOME")
        if home is None:
            pytest.fail(
                f"{kind.value} sandbox live test requires HOME or {auth_environment_variable}"
            )
        auth_file = str(Path(home) / default_auth_path)
    if not Path(auth_file).is_file():
        pytest.fail(f"{kind.value} sandbox auth file was not found: {auth_file}")

    scopes: set[str] = set()
    resolve = ScopedSandboxManager.for_configuration

    async def track_scope(
        manager: ScopedSandboxManager, configuration: HarnessConfiguration
    ) -> IsolatedSandbox:
        sandbox = await resolve(manager, configuration)
        scopes.add(sandbox.name)
        monkeypatch.setenv(LIVE_CONTAINER_ENV, sandbox.name)
        return sandbox

    if credential_environment_variable is not None:
        monkeypatch.delenv(credential_environment_variable, raising=False)
    monkeypatch.setenv(auth_environment_variable, auth_file)
    monkeypatch.setenv("TTH_SANDBOX_MOUNT_ROOTS", str(tmp_path_factory.getbasetemp()))
    monkeypatch.setenv("TTH_SANDBOX_STATE_DIR", str(tmp_path_factory.mktemp("gateway-state")))
    monkeypatch.setattr(ScopedSandboxManager, "for_configuration", track_scope)
    try:
        yield
    finally:
        import docker
        from docker.errors import NotFound

        client = docker.from_env()
        try:
            for container_name in scopes:
                for suffix in ("-gateway", ""):
                    with suppress(NotFound):
                        client.containers.get(container_name + suffix).remove(force=True)
                with suppress(NotFound):
                    client.networks.get(container_name + "-network").remove()
                for suffix in ("home", "data"):
                    with suppress(NotFound):
                        client.volumes.get(f"{container_name}-{suffix}").remove()
        finally:
            client.close()


class LiveStream:
    """Pull one SSE iterator sequentially and resolve interactions as they arrive."""

    def __init__(
        self,
        items: AsyncIterator[ConversationStreamItem],
        on_event: Callable[[ConversationEvent], Awaitable[None]],
    ) -> None:
        self._items = items
        self._on_event = on_event

    async def wait_until(
        self,
        predicate: Callable[[ConversationEvent], bool],
        *,
        timeout: float = 180.0,
    ) -> list[ConversationEvent]:
        collected: list[ConversationEvent] = []

        async def _run() -> None:
            async for item in self._items:
                if not isinstance(item, ConversationEvent):
                    continue
                collected.append(item)
                await self._on_event(item)
                if predicate(item):
                    return
            raise AssertionError("live event stream ended before expected event")

        await asyncio.wait_for(_run(), timeout=timeout)
        return collected

    async def collect_turn(
        self,
        turn_id: UUID,
        *,
        expected_terminal: str = "turn_completed",
        timeout: float = 180.0,
        min_interactions: int = 0,
        require_usage: bool = False,
    ) -> list[ConversationEvent]:
        window = await self.wait_until(
            lambda event: event.type in TERMINAL_TYPES and event_turn_id(event) == turn_id,
            timeout=timeout,
        )
        return _assert_turn(
            window,
            turn_id,
            expected_terminal=expected_terminal,
            min_interactions=min_interactions,
            require_usage=require_usage,
        )

    async def collect_busy_turn(
        self,
        turn_id: UUID,
        *,
        on_progress: Callable[[], Awaitable[None]],
        expected_terminal: str,
        timeout: float = 180.0,
    ) -> list[ConversationEvent]:
        collected: list[ConversationEvent] = []
        progressed = False

        async def _run() -> None:
            nonlocal progressed
            async for item in self._items:
                if not isinstance(item, ConversationEvent):
                    continue
                collected.append(item)
                await self._on_event(item)
                if (
                    not progressed
                    and item.type == "turn_started"
                    and event_turn_id(item) == turn_id
                ):
                    progressed = True
                    await on_progress()
                if item.type in TERMINAL_TYPES and event_turn_id(item) == turn_id:
                    assert item.type == expected_terminal, f"live turn ended with {item.type}"
                    return
            raise AssertionError("live event stream ended before expected event")

        try:
            await asyncio.wait_for(_run(), timeout=timeout)
        except TimeoutError:
            raise AssertionError(
                f"busy turn did not end {expected_terminal} within {timeout}s; "
                f"events: {[item.type for item in collected]}"
            ) from None
        assert progressed, "busy turn made no progress before terminal"
        return collected


# The isolated sandbox container's name, for tests that inspect it directly.
LIVE_CONTAINER_ENV = "TALKTOHARNESSES_LIVE_SANDBOX_CONTAINER"

RTK_REWRITE_PROMPT = (
    "Your only task is to invoke the native shell tool with this exact command: "
    "`git status`. Do not add flags, do not run anything else, and do not respond "
    "with text before invoking the tool."
)


async def assert_rtk_rewrite(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
) -> None:
    """Prove RTK rewrote a shell command inside the sandbox (``git status`` → ``rtk git status``).

    For kinds with a transparent RTK hook or plugin. Event streams report the
    model's original tool call, so the evidence is RTK's own history in the
    sandbox home: every rewrite it executes is logged there and
    ``rtk gain --history`` lists it.
    """
    submitted = await client.submit_turn(
        conversation_id,
        prompt=RTK_REWRITE_PROMPT,
        idempotency_key=f"rtk-rewrite-{conversation_id}",
    )
    events = await stream.collect_turn(submitted.turn.id)
    tool_events = [
        (event.type, event.model_dump_json()[:400])
        for event in events
        if event.type.startswith(("tool_", "interaction_"))
    ]
    assert tool_events, (
        f"the harness ran no tool for the rtk prompt; assistant text: {assistant_text(events)!r}"
    )
    history = await asyncio.to_thread(_sandbox_rtk_history)
    assert "rtk git status" in history, (
        "rtk did not rewrite `git status` inside the sandbox; "
        f"rtk history: {history!r}; tool events: {tool_events}"
    )


RTK_RULES_PROMPT = (
    "Check this repository's git status using the native shell tool, then reply "
    "with one short sentence."
)


async def assert_rtk_rules(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    kind: HarnessKind,
    workspace: Path,
) -> None:
    """Prove a kind without an RTK hook got RTK's rules and its model follows them.

    The rules are seeded into the kind's rules file at sandbox preparation, so
    that part is deterministic. Whether the model prefixes ``rtk`` is up to the
    model, so the prompt names no command form: a plain ``git status`` here
    means the rules did not reach or did not steer the model. The evidence is
    rtk's history or, failing that, the requested command: a harness that runs
    unapproved commands in its own sandbox (Codex) keeps ``$HOME`` read-only
    for them, so rtk cannot record those runs.
    """
    spec = RTK_INIT_SPECS.get(kind)
    assert spec is not None and spec.rules_file is not None, f"{kind.value} seeds no RTK rules"
    check = (
        "from pathlib import Path\n"
        "rules = (Path.home() / '.codex' / 'RTK.md').read_text().strip()\n"
        f"assert rules and rules in (Path.home() / {spec.rules_file!r}).read_text()\n"
    )
    exit_code, output = await asyncio.to_thread(_sandbox_exec, ["python3", "-c", check])
    assert exit_code == 0, f"RTK rules are not seeded into ~/{spec.rules_file}: {output}"
    # Without a hook, rtk records a command only once it ran successfully, and
    # ``git status`` needs a repository.
    if not (workspace / ".git").exists():
        await asyncio.to_thread(subprocess.run, ["git", "init", "-q", str(workspace)], check=True)

    submitted = await client.submit_turn(
        conversation_id,
        prompt=RTK_RULES_PROMPT,
        idempotency_key=f"rtk-rules-{conversation_id}",
    )
    events = await stream.collect_turn(submitted.turn.id)
    history = await asyncio.to_thread(_sandbox_rtk_history)
    requested = [
        (event.payload.tool_name, event.payload.arguments)
        for event in events
        if isinstance(event.payload, ToolRequestedPayload)
    ]
    assert "rtk git" in history or any("rtk git" in str(args) for _, args in requested), (
        f"{kind.value} ran git without rtk despite the seeded rules; rtk history: {history!r}; "
        f"requested tools: {requested}"
    )


def _sandbox_exec(argv: list[str]) -> tuple[int | None, str]:
    """Run ``argv`` as the agent user in the live sandbox container."""
    import docker

    container_name = os.environ[LIVE_CONTAINER_ENV]
    client = docker.from_env()
    try:
        container = client.containers.get(container_name)
        exit_code, output = container.exec_run(argv, user="agent")
    finally:
        client.close()
    raw = output if isinstance(output, bytes) else b"".join(output)
    return exit_code, raw.decode("utf-8", errors="replace")


def _sandbox_rtk_history() -> str:
    """``rtk gain --history`` output from the live sandbox container's home."""
    exit_code, text = _sandbox_exec(["rtk", "gain", "--history"])
    assert exit_code == 0, f"rtk gain --history failed: {text}"
    return text


def unique_prompt(prefix: str, *, mention_permission: bool = True) -> str:
    token = uuid4().hex[:12]
    # Workspace-relative write keeps Claude from treating /tmp markers as injection.
    # Explicit shell + python3 keeps broker approvals on Codex/Grok/Cursor allowlists.
    if mention_permission:
        return (
            f"{prefix} token={token}. Use the native shell tool to run "
            f"`python3 -c \"open('live-{token}.txt','w').write('live-ok')\"` "
            "and request permission through the provider before completing."
        )
    # Claude flags terse "your only task / exact command" directives as prompt
    # injection, so phrase the request as an ordinary user ask with a reason.
    return (
        f"I'm checking that file writes work in this workspace ({prefix}, run {token}). "
        "Please create the file by running this command with your shell tool: "
        f"`python3 -c \"open('live-{token}.txt','w').write('live-ok')\"`. "
        "Then let me know it's done."
    )


def unique_edit_prompt(prefix: str) -> str:
    """Drive the harness's native file-write tool rather than the shell.

    Grok forwards its Write/SearchReplace tool inputs on permission requests
    (captured at 1.0.13), so this prompt proves those shapes stay allowlisted.
    """
    token = uuid4().hex[:12]
    return (
        f"{prefix} token={token}. Use your native file write tool (not the shell) to "
        f"create `live-{token}.md` in the current directory containing exactly "
        "`live-ok`. Do not ask any questions."
    )


def unique_multi_prompt(prefix: str, *, mention_permission: bool = True) -> str:
    token = uuid4().hex[:12]
    if mention_permission:
        return (
            f"{prefix} token={token}. Use the native shell tool twice: first run "
            f"`python3 -c \"open('live-{token}-a.txt','w').write('a')\"` then "
            f"`python3 -c \"open('live-{token}-b.txt','w').write('b')\"`. "
            "Request permission through the provider for each command before completing."
        )
    return (
        f"I'm checking that file writes work in this workspace ({prefix}, run {token}). "
        "Please create two files by running these commands with your shell tool, "
        "one after the other: "
        f"`python3 -c \"open('live-{token}-a.txt','w').write('a')\"` and then "
        f"`python3 -c \"open('live-{token}-b.txt','w').write('b')\"`. "
        "Then let me know they're done."
    )


def unique_busy_prompt(prefix: str, *, use_shell: bool) -> str:
    if use_shell:
        return (
            f"{prefix}. Use the native shell tool to run "
            '`python3 -c "import time; time.sleep(30)"` '
            "and request permission before running it. Do not finish until it completes."
        )
    return (
        f"{prefix}. Count slowly from 1 to 800 in your reply, one number per line, "
        "without using tools. Do not skip or summarize; write every number."
    )


def unique_nested_prompt(prefix: str) -> str:
    token = uuid4().hex[:12]
    return (
        f"{prefix} token={token}. Use a subagent or task tool to write "
        f"`live-{token}.txt` containing live-ok, then finish."
    )


def unique_text_prompt(prefix: str) -> str:
    token = f"{prefix}-{uuid4().hex[:12]}"
    return f"Reply with exactly this token and do not use tools: {token}"


async def close_stream(items: object) -> None:
    """Close an event stream iterator from ``stream_conversation_events``."""
    closer = getattr(items, "aclose", None)
    if closer is not None:
        await closer()


def _idempotency_key(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


def _assert_turn(
    window: Sequence[ConversationEvent],
    turn_id: UUID,
    *,
    expected_terminal: str,
    min_interactions: int,
    require_usage: bool = False,
) -> list[ConversationEvent]:
    matching = [event for event in window if event_turn_id(event) == turn_id]
    terminals = [event for event in matching if event.type in TERMINAL_TYPES]
    assert terminals, "live turn did not produce a terminal event"
    assert terminals[0].type == expected_terminal, (
        f"live turn ended with {terminals[0].type}: {terminals[0].model_dump_json()[:1500]}"
    )
    interactions = [event for event in matching if event.type == "interaction_requested"]
    if min_interactions:
        assert len(interactions) >= min_interactions, (
            f"live turn completed with {len(interactions)} interactions; "
            f"expected >= {min_interactions}; events: {[event.type for event in matching]}; "
            f"assistant text: {assistant_text(matching)!r}"
        )
    if require_usage:
        _assert_token_usage(matching, terminals[0])
    return matching


def assistant_text(events: Sequence[ConversationEvent]) -> str:
    parts: list[str] = []
    for event in events:
        payload = event.payload
        text = getattr(payload, "text", None) or getattr(payload, "delta", None)
        if isinstance(text, str) and event.type.startswith("assistant_message"):
            parts.append(text)
    return "".join(parts)[:2000]


def _assert_token_usage(
    matching: Sequence[ConversationEvent],
    terminal: ConversationEvent,
) -> None:
    usage_events: list[tuple[int, UsageUpdatedPayload]] = []
    for index, event in enumerate(matching):
        if isinstance(event.payload, UsageUpdatedPayload):
            usage_events.append((index, event.payload))
    assert usage_events, (
        "live turn did not produce usage_updated before terminal; "
        f"events: {[event.type for event in matching]}"
    )
    usage_index, usage = usage_events[-1]
    assert usage_index < matching.index(terminal), "live turn produced usage_updated after terminal"
    values: tuple[int | None, ...] = (
        usage.input_tokens,
        usage.output_tokens,
        usage.total_tokens,
        usage.cached_input_tokens,
    )
    reported = [value for value in values if value is not None]
    assert reported, "live usage_updated did not report any token values"
    assert all(value >= 0 for value in reported), "live usage_updated reported negative tokens"
    assert any(value > 0 for value in reported), "live usage_updated reported only zero tokens"


async def resolve_interaction(
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    event: ConversationEvent,
    *,
    decision: ApprovalDecision = ApprovalDecision.ALLOW_ONCE,
) -> None:
    """Answer a question with each first option, or an approval with ``decision``."""
    payload = event.payload
    if not isinstance(payload, InteractionRequestedPayload):
        return
    request = payload.request
    if request.kind == "structured_question":
        answers: dict[str, list[str]] = {}
        for question in request.questions:
            options = question.options
            value = options[0].value if options else "yes"
            answers[question.id] = [value]
        await client.resolve_interaction(
            conversation_id,
            payload.interaction_id,
            answers=answers,
        )
        return
    assert decision in request.available_decisions, (
        f"{decision.value} is not offered for {request.tool_name!r}: {request.available_decisions}"
    )
    await client.resolve_interaction(
        conversation_id,
        payload.interaction_id,
        decision=decision,
    )


@dataclass
class InteractionResolver:
    """Resolve a conversation's interactions as they stream; the decision can change."""

    client: AsyncTalkToHarnessesClient
    conversation_id: UUID
    decision: ApprovalDecision = ApprovalDecision.ALLOW_ONCE
    # (interaction kind, approval decision or None for a question), in order.
    resolved: list[tuple[str, ApprovalDecision | None]] = field(
        default_factory=list[tuple[str, ApprovalDecision | None]]
    )

    async def __call__(self, event: ConversationEvent) -> None:
        payload = event.payload
        if not isinstance(payload, InteractionRequestedPayload):
            return
        kind = payload.request.kind
        decision = None if kind == "structured_question" else self.decision
        await resolve_interaction(
            self.client,
            self.conversation_id,
            event,
            decision=decision or ApprovalDecision.ALLOW_ONCE,
        )
        self.resolved.append((kind, decision))


def _session_native_id(
    events: Sequence[ConversationEvent],
    payload_type: type[SessionStartedPayload] | type[SessionResumedPayload],
) -> str:
    for event in events:
        if isinstance(event.payload, payload_type) and event.payload.native_session_id:
            return event.payload.native_session_id
    raise AssertionError(f"missing {payload_type.__name__} native_session_id")


async def exercise_advertised_features(
    stream: LiveStream,
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    caps: HarnessCapabilities,
    *,
    use_shell: bool = True,
    mention_permission: bool = True,
) -> None:
    """Prove each advertised capability that has a published live gate."""
    if caps.supports_multi_interaction:
        submitted = await client.submit_turn(
            conversation_id,
            prompt=unique_multi_prompt(
                "multi-turn",
                mention_permission=mention_permission,
            ),
            idempotency_key=_idempotency_key("multi"),
        )
        await stream.collect_turn(submitted.turn.id, min_interactions=2)

    if caps.supports_nested_activity:
        submitted = await client.submit_turn(
            conversation_id,
            prompt=unique_nested_prompt("nested-turn"),
            idempotency_key=_idempotency_key("nested"),
        )
        nested_events = await stream.collect_turn(submitted.turn.id)
        assert any(event.type == "activity_started" for event in nested_events), (
            "nested-activity gate did not observe activity_started"
        )

    if caps.supports_steer:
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

    if caps.supports_interrupt:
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
        window = await stream.wait_until(
            lambda event: (
                event.type in TERMINAL_TYPES and event_turn_id(event) == submitted.turn.id
            ),
        )
    finally:
        resolver.decision = ApprovalDecision.ALLOW_ONCE
    events = [event for event in window if event_turn_id(event) == submitted.turn.id]
    terminal = events[-1]
    assert terminal.type in {"turn_completed", "turn_interrupted"}, (
        f"the denied turn ended with {terminal.type}: {terminal.model_dump_json()[:1500]}"
    )
    denied = [item for item in resolver.resolved[before:] if item[1] is ApprovalDecision.DENY]
    assert denied, f"no approval was asked for, so none was denied: {[e.type for e in events]}"
    assert not marker.exists(), "the denied command ran anyway"
    # The command names the file; other tools may still be handed the token.
    command_tools = {
        event.payload.tool_id
        for event in events
        if isinstance(event.payload, ToolRequestedPayload)
        and marker.name in str(event.payload.arguments)
    }
    succeeded = [
        event.payload.tool_name
        for event in events
        if isinstance(event.payload, ToolCompletedPayload)
        and event.payload.tool_id in command_tools
        and event.payload.outcome is ToolOutcome.SUCCESS
    ]
    assert not succeeded, f"a denied tool reported success: {succeeded}"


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
) -> None:
    """Prove a per-turn model applies to its turn and the next turn restores the baseline.

    Where the provider reports which model wrote a message, the reports must
    show the switch and the restore; otherwise both turns must complete.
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
        return
    overridden = await turn("model-override", override)
    restored = await turn("model-restore", None)
    print(f"model_override={override} reported={baseline}/{overridden}/{restored}")
    if baseline and overridden and restored:
        assert overridden != baseline, f"turn model {override} was ignored: {overridden}"
        assert restored == baseline, f"the baseline model was not restored: {restored}"


async def exercise_effort(
    live: LiveHttp,
    caps: HarnessCapabilities,
    configuration: HarnessConfiguration,
) -> None:
    """Prove a harness configured with a non-default effort starts and completes a turn."""
    advertised = [item.id for item in effective_efforts(caps, configuration.model)]
    if not advertised:
        return
    others = [effort for effort in advertised if effort != configuration.effort]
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
    stream = LiveStream(items, InteractionResolver(client, conversation_id))
    try:
        submitted = await client.submit_turn(
            conversation_id,
            prompt=unique_text_prompt("effort-turn"),
            idempotency_key=_idempotency_key("effort"),
        )
        window = await stream.wait_until(
            lambda event: (
                event.type in TERMINAL_TYPES and event_turn_id(event) == submitted.turn.id
            ),
        )
        _assert_turn(
            window,
            submitted.turn.id,
            expected_terminal="turn_completed",
            min_interactions=0,
            require_usage=True,
        )
        started = [e.payload for e in window if isinstance(e.payload, SessionStartedPayload)]
        assert [payload.effort for payload in started] == [effort], started
    finally:
        closer = getattr(items, "aclose", None)
        if closer is not None:
            await closer()
    print(f"effort={effort}")


async def run_live_gate(
    live: LiveHttp,
    *,
    configuration: HarnessConfiguration,
    question_tool: str | None,
    rtk: Literal["hook", "rules"] | None,
    mcp: bool = True,
    override_model: str | None = None,
    min_create_interactions: int = 1,
    min_resume_interactions: int = 1,
    use_shell: bool = True,
    mention_permission: bool = True,
    prompt_fn: Callable[[str], str] = unique_prompt,
) -> HarnessProjection:
    """Create, probe, turn, close runtime, resume, and exercise every advertised feature.

    ``question_tool`` names the kind's native question tool and ``rtk`` how
    the kind applies RTK; each gate states both, and None only where the kind
    has no such thing. ``mcp`` attaches the fake MCP server, and must match
    what the kind advertises.
    """
    client = live.client
    if mcp:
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
    assert caps.supports_mcp_servers is mcp, (
        f"{configuration.kind.value} advertises supports_mcp_servers="
        f"{caps.supports_mcp_servers} but the gate set mcp={mcp}"
    )
    print(f"probed_version={caps.version}")
    if probe.version_advisory is not None:
        print(f"version_advisory={probe.version_advisory.status}")

    snapshot = await client.create_conversation(harness.id, title="live-gate")
    conversation_id = snapshot.detail.conversation.id
    items = client.stream_conversation_events(conversation_id)
    resolver = InteractionResolver(client, conversation_id)
    stream = LiveStream(items, resolver)
    try:
        created = await client.submit_turn(
            conversation_id,
            prompt=prompt_fn("create-turn"),
            idempotency_key=_idempotency_key("create"),
        )
        first_window = await stream.wait_until(
            lambda event: event.type in TERMINAL_TYPES and event_turn_id(event) == created.turn.id,
        )
        _assert_turn(
            first_window,
            created.turn.id,
            expected_terminal="turn_completed",
            min_interactions=min_create_interactions,
            require_usage=True,
        )
        first_native = _session_native_id(first_window, SessionStartedPayload)
        if rtk == "hook":
            await assert_rtk_rewrite(stream, client, conversation_id)
        elif rtk == "rules":
            await assert_rtk_rules(
                stream, client, conversation_id, configuration.kind, live.workspace
            )

        await live.close_runtime(conversation_id)
        resumed_turn = await client.submit_turn(
            conversation_id,
            prompt=prompt_fn("resume-turn"),
            idempotency_key=_idempotency_key("resume"),
        )
        resume_window = await stream.wait_until(
            lambda event: (
                event.type in TERMINAL_TYPES and event_turn_id(event) == resumed_turn.turn.id
            ),
        )
        assert any(event.type == "session_closed" for event in resume_window), (
            "runtime close did not produce session_closed before resume"
        )
        _assert_turn(
            resume_window,
            resumed_turn.turn.id,
            expected_terminal="turn_completed",
            min_interactions=min_resume_interactions,
            require_usage=True,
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

        if mcp:
            await exercise_mcp_server(stream, client, conversation_id, live.mcp)
        if question_tool is not None:
            await exercise_structured_question(stream, client, conversation_id, question_tool)
        if use_shell and not configuration.yolo:
            await exercise_denied_approval(
                stream,
                client,
                conversation_id,
                resolver,
                live.workspace,
                mention_permission=mention_permission,
            )
        await exercise_model_override(
            stream, client, conversation_id, caps, configuration, override_model
        )
        await exercise_advertised_features(
            stream,
            client,
            conversation_id,
            caps,
            use_shell=use_shell,
            mention_permission=mention_permission,
        )
    finally:
        closer = getattr(items, "aclose", None)
        if closer is not None:
            await closer()

    await exercise_effort(live, caps, configuration)
    print(f"live_gate_passed probed_version={caps.version}")
    return harness


async def probe_until_ready(
    client: AsyncTalkToHarnessesClient,
    harness_id: UUID,
    *,
    deadline_seconds: float = 1500.0,
) -> HarnessProbeProjection:
    """Probe, retrying while the sandbox is being prepared (image build/boot)."""
    deadline = asyncio.get_running_loop().time() + deadline_seconds
    while True:
        try:
            return await client.probe_harness(harness_id, timeout=120.0)
        except APIError as exc:
            if exc.code != "sandbox_preparing":
                raise
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("sandbox was still preparing at the deadline") from exc
            await asyncio.sleep(5.0)


async def scoped_configuration(
    client: AsyncTalkToHarnessesClient, configuration: HarnessConfiguration
) -> HarnessConfiguration:
    revision = await client.save_sandbox_policy(
        uuid4(),
        SaveSandboxPolicy(
            policy=SandboxPolicy(project_root=configuration.working_directory),
            expected_revision=0,
        ),
    )
    return configuration.model_copy(update={"sandbox_policy": revision.ref})
