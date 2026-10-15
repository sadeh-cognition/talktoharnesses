"""Shared helpers for opt-in live create/resume/feature gates over HTTP."""

from __future__ import annotations

import asyncio
import os
import subprocess
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Generator, Sequence
from contextlib import aclosing, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from tests.live.fake_mcp import FakeMcpServer
from tests.live.report import GateReport, MissingUsage
from tth_types.sandbox import SandboxPolicy, SaveSandboxPolicy

from talktoharnesses.client import APIError, AsyncTalkToHarnessesClient, ConversationStreamItem
from talktoharnesses.domain.enums import (
    ApprovalDecision,
    ApprovalRuleDecision,
    HarnessKind,
)
from talktoharnesses.domain.events import (
    ConversationEvent,
    InteractionRequestedPayload,
    ToolRequestedPayload,
    UsageUpdatedPayload,
    event_turn_id,
)
from talktoharnesses.domain.models import (
    ApprovalAction,
    ApprovalMatcher,
    ApprovalRequestPayload,
    ApprovalRuleInput,
    BlanketNetworkMatcher,
    CommandApprovalAction,
    ConversationRuleScope,
    ExactArgvMatcher,
    ExactPathMatcher,
    FileApprovalAction,
    HarnessConfiguration,
    HarnessProbeProjection,
)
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


class StreamTimeout(TimeoutError):
    """``LiveStream.wait_until`` timed out; ``events`` holds what it read until then."""

    def __init__(self, timeout: float, events: list[ConversationEvent]) -> None:
        super().__init__(
            f"no expected event within {timeout}s; read {[event.type for event in events]}"
        )
        self.events = events


class LiveStream:
    """Read a conversation's events in order and resolve interactions as they arrive.

    The stream remembers the last event it read. A read that times out
    cancels the underlying iterator, so the next read reopens it after that
    event: a step that timed out does not cut the stream for the steps after
    it. Use it as an async context manager, or ``aclose`` it, to close it.
    """

    def __init__(
        self,
        open_items: Callable[[int], AsyncIterator[ConversationStreamItem]],
        on_event: Callable[[ConversationEvent], Awaitable[None]],
        report: GateReport | None = None,
        *,
        after_sequence: int = 0,
    ) -> None:
        # ``open_items(sequence)`` streams the events after ``sequence``.
        self._open_items = open_items
        self._items: AsyncIterator[ConversationStreamItem] | None = None
        self._on_event = on_event
        self.sequence = after_sequence
        # With a report, a turn without usage is recorded there and the gate
        # fails at its end; without one it fails at once.
        self.report = report

    @classmethod
    def for_conversation(
        cls,
        client: AsyncTalkToHarnessesClient,
        conversation_id: UUID,
        on_event: Callable[[ConversationEvent], Awaitable[None]],
        report: GateReport | None = None,
        *,
        after_sequence: int = 0,
    ) -> LiveStream:
        return cls(
            lambda sequence: client.stream_conversation_events(
                conversation_id, after_sequence=sequence
            ),
            on_event,
            report,
            after_sequence=after_sequence,
        )

    async def __aenter__(self) -> LiveStream:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def skip_to(self, sequence: int) -> None:
        """Read only the events after ``sequence``; earlier ones are neither read nor answered."""
        await self.aclose()
        self.sequence = sequence

    async def aclose(self) -> None:
        items, self._items = self._items, None
        await close_stream(items)

    async def _events(self) -> AsyncGenerator[ConversationEvent]:
        if self._items is None:
            self._items = self._open_items(self.sequence)
        async for item in self._items:
            if not isinstance(item, ConversationEvent):
                continue
            # Advanced before the event is handled: a read cancelled while it
            # answers an interaction must not answer it again after reopening.
            self.sequence = item.sequence
            await self._on_event(item)
            yield item
        raise AssertionError("live event stream ended before expected event")

    async def _read(
        self, handle: Callable[[ConversationEvent], Awaitable[bool]], timeout: float
    ) -> None:
        """Handle events until ``handle`` returns true; reopen next time if it times out."""

        async def _run() -> None:
            async with aclosing(self._events()) as events:
                async for event in events:
                    if await handle(event):
                        return

        try:
            await asyncio.wait_for(_run(), timeout=timeout)
        except TimeoutError:
            # The cancelled read ended the iterator.
            await self.aclose()
            raise

    async def wait_until(
        self,
        predicate: Callable[[ConversationEvent], bool],
        *,
        timeout: float = 180.0,
    ) -> list[ConversationEvent]:
        collected: list[ConversationEvent] = []

        async def handle(event: ConversationEvent) -> bool:
            collected.append(event)
            return predicate(event)

        try:
            await self._read(handle, timeout)
        except TimeoutError:
            raise StreamTimeout(timeout, collected) from None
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
            report=self.report,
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

        async def handle(event: ConversationEvent) -> bool:
            nonlocal progressed
            collected.append(event)
            if not progressed and event.type == "turn_started" and event_turn_id(event) == turn_id:
                progressed = True
                await on_progress()
            if event.type in TERMINAL_TYPES and event_turn_id(event) == turn_id:
                assert event.type == expected_terminal, f"live turn ended with {event.type}"
                return True
            return False

        try:
            await self._read(handle, timeout)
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
    report: GateReport | None = None,
) -> list[ConversationEvent]:
    matching = [event for event in window if event_turn_id(event) == turn_id]
    terminals = [event for event in matching if event.type in TERMINAL_TYPES]
    assert terminals, "live turn did not produce a terminal event"
    assert terminals[0].type == expected_terminal, (
        f"live turn ended with {terminals[0].type}: {terminals[0].model_dump_json()[:1500]}"
    )
    interactions = [event for event in matching if event.type == "interaction_requested"]
    if min_interactions:
        # Tools first: they say why nothing asked, and the step table keeps the start.
        tools = [
            (event.payload.tool_name, event.payload.arguments)
            for event in matching
            if isinstance(event.payload, ToolRequestedPayload)
        ]
        events = [event.type for event in matching if not event.type.endswith("_delta")]
        assert len(interactions) >= min_interactions, (
            f"live turn completed with {len(interactions)} interactions; "
            f"expected >= {min_interactions}; tools: {tools}; events: {events}; "
            f"assistant text: {assistant_text(matching)!r}"
        )
    if require_usage:
        try:
            _assert_token_usage(matching, terminals[0])
        except MissingUsage as exc:
            if report is None:
                raise
            report.usage_failures.append(f"turn {turn_id}: {str(exc)[:300]}")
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
    if not usage_events:
        raise MissingUsage(
            "live turn did not produce usage_updated before terminal; "
            f"events: {[event.type for event in matching]}"
        )
    usage_index, usage = usage_events[-1]
    if usage_index > matching.index(terminal):
        raise MissingUsage("live turn produced usage_updated after terminal")
    values: tuple[int | None, ...] = (
        usage.input_tokens,
        usage.output_tokens,
        usage.total_tokens,
        usage.cached_input_tokens,
    )
    reported = [value for value in values if value is not None]
    if not reported:
        raise MissingUsage("live usage_updated did not report any token values")
    if not all(value >= 0 for value in reported):
        raise MissingUsage("live usage_updated reported negative tokens")
    if not any(value > 0 for value in reported):
        raise MissingUsage("live usage_updated reported only zero tokens")


async def resolve_interaction(
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    event: ConversationEvent,
    *,
    decision: ApprovalDecision = ApprovalDecision.ALLOW_ONCE,
    create_rule: ApprovalRuleInput | None = None,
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
        create_rule=create_rule,
    )


@dataclass
class InteractionResolver:
    """Resolve a conversation's interactions as they stream; the policy can change."""

    client: AsyncTalkToHarnessesClient
    conversation_id: UUID
    decision: ApprovalDecision = ApprovalDecision.ALLOW_ONCE
    # With ``rule`` set, each approval is answered together with a
    # conversation-scoped rule matching the request's normalized action.
    rule: ApprovalRuleDecision | None = None
    # ``prefer`` answers an approval whenever the request offers it; otherwise
    # ``decision`` does.
    prefer: ApprovalDecision | None = None
    # With ``hold`` set, approvals are recorded but left for a rule to resolve:
    # a manual answer could win the race against the automatic one.
    hold: bool = False
    # With ``target`` set, ``rule``, ``prefer``, ``decision`` and ``hold`` apply
    # only to approvals that name it; any other approval (the model calling an
    # earlier turn's MCP tool again, say) is allowed once.
    target: str | None = None
    # (interaction kind, approval decision or None for a question), in order.
    resolved: list[tuple[str, ApprovalDecision | None]] = field(
        default_factory=list[tuple[str, ApprovalDecision | None]]
    )
    # Every approval request seen, answered or held.
    approvals: list[ApprovalRequestPayload] = field(default_factory=list[ApprovalRequestPayload])

    async def __call__(self, event: ConversationEvent) -> None:
        payload = event.payload
        if not isinstance(payload, InteractionRequestedPayload):
            return
        request = payload.request
        if not isinstance(request, ApprovalRequestPayload):
            await resolve_interaction(self.client, self.conversation_id, event)
            self.resolved.append((request.kind, None))
            return
        self.approvals.append(request)
        if not self.targets(request):
            await resolve_interaction(self.client, self.conversation_id, event)
            self.resolved.append((request.kind, ApprovalDecision.ALLOW_ONCE))
            return
        if self.hold:
            return
        create_rule = None
        if self.rule is not None:
            assert request.action is not None, (
                f"the approval for {request.tool_name!r} carried no normalized action, "
                "so no rule can match it"
            )
            rule = ApprovalRuleInput(
                decision=self.rule,
                scope=ConversationRuleScope(conversation_id=self.conversation_id),
                matcher=rule_matcher(request.action),
            )
            # Resolve creates only an allow rule with its allow_once answer
            # (create-and-allow); a deny rule goes through the rules endpoint.
            if self.rule is ApprovalRuleDecision.ALLOW:
                create_rule = rule
            else:
                await self.client.create_approval_rule(rule)
        decision = self.decision
        if self.prefer is not None and self.prefer in request.available_decisions:
            decision = self.prefer
        await resolve_interaction(
            self.client,
            self.conversation_id,
            event,
            decision=decision,
            create_rule=create_rule,
        )
        self.resolved.append((request.kind, decision))

    def targets(self, request: ApprovalRequestPayload) -> bool:
        """Whether the step's policy applies to ``request``."""
        return self.target is None or self.target in request.model_dump_json()


def rule_matcher(action: ApprovalAction) -> ApprovalMatcher:
    """The exact matcher for a normalized approval action."""
    if isinstance(action, CommandApprovalAction):
        return ExactArgvMatcher(argv=action.argv)
    if isinstance(action, FileApprovalAction):
        return ExactPathMatcher(path=action.path, operation=action.operation)
    return BlanketNetworkMatcher()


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
