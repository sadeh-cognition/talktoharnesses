"""Claude session-scoped approvals and permission modes."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionUpdate
from claude_agent_sdk.types import PermissionRuleValue
from tth_types.adapter import (
    HarnessInteractionRequest,
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
)
from tth_types.enums import ApprovalDecision, ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    InteractionAnswer,
    LaunchSnapshot,
)

from tth_claude.harness.adapter import ClaudeAdapter
from tth_claude.harness.compatibility import ClaudeReleaseRecord, match_release


def _turn_adapter() -> tuple[ClaudeAdapter, HarnessSession]:
    adapter = ClaudeAdapter()
    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
        native_session_id="claude-1",
    )
    adapter._session = session
    adapter._normalizer.set_session("claude-1")
    adapter._normalizer.begin_turn(uuid4())
    return adapter, session


async def _ask(
    adapter: ClaudeAdapter,
    session: HarnessSession,
    tool_name: str,
    tool_input: dict[str, Any],
    decision: ApprovalDecision,
    *,
    suggestions: list[Any] | None = None,
) -> Any:
    """Run one ``can_use_tool`` call, answering the approval it publishes."""
    task = asyncio.create_task(
        adapter._can_use_tool(
            tool_name,
            tool_input,
            SimpleNamespace(tool_use_id="tool-1", suggestions=suggestions or []),
        )
    )
    event = await asyncio.wait_for(adapter._event_q.get(), timeout=1.0)
    assert isinstance(event, HarnessInteractionRequest)
    await adapter.answer_interaction(
        session,
        InteractionAnswer(interaction_id=event.payload.interaction_id, decision=decision),
    )
    return await asyncio.wait_for(task, timeout=1.0)


def _wire(result: Any) -> list[dict[str, Any]] | None:
    """The ``updatedPermissions`` the SDK sends for an allow result."""
    assert isinstance(result, PermissionResultAllow)
    if result.updated_permissions is None:
        return None
    return [update.to_dict() for update in result.updated_permissions]


_EXACT_LS = [
    {
        "type": "addRules",
        "destination": "session",
        "rules": [{"toolName": "Bash", "ruleContent": "ls"}],
        "behavior": "allow",
    }
]


@pytest.mark.asyncio
async def test_allow_session_grants_the_exact_call_for_the_session() -> None:
    adapter, session = _turn_adapter()

    result = await _ask(adapter, session, "Bash", {"command": "ls"}, ApprovalDecision.ALLOW_SESSION)
    # The CLI gets the one rule as narrow as the adapter's grant.
    assert _wire(result) == _EXACT_LS

    # The forced ask still routes the next call here; it is allowed unasked,
    # whatever the model writes as the call's description.
    again = await adapter._can_use_tool(
        "Bash",
        {"command": "ls", "description": "List files again"},
        SimpleNamespace(tool_use_id="tool-2", suggestions=[]),
    )
    assert isinstance(again, PermissionResultAllow)
    assert again.updated_permissions is None
    assert adapter._event_q.empty()

    # Another command, or another tool, still asks.
    other = await _ask(adapter, session, "Bash", {"command": "pwd"}, ApprovalDecision.ALLOW_ONCE)
    assert _wire(other) is None
    edit = await _ask(
        adapter, session, "Edit", {"file_path": "/tmp/a"}, ApprovalDecision.ALLOW_ONCE
    )
    assert _wire(edit) is None


# What the CLI suggests, none of which ALLOW_SESSION may forward: each grants
# more than the one call the user approved.
_BROAD_SUGGESTIONS: list[Any] = [
    {
        "type": "addRules",
        "rules": [{"toolName": "Bash", "ruleContent": "npm test:*"}],
        "behavior": "allow",
        "destination": "localSettings",
    },
    {"type": "addRules", "rules": [{"toolName": "Edit"}], "behavior": "allow"},
    {"type": "addRules", "rules": [{"toolName": "Edit", "ruleContent": "//other/**"}]},
    {"type": "addDirectories", "directories": ["/other"], "destination": "session"},
    {"type": "setMode", "mode": "acceptEdits", "destination": "session"},
    "garbage",
    PermissionUpdate(
        type="addRules",
        rules=[PermissionRuleValue(tool_name="Edit")],
        behavior="allow",
        destination="projectSettings",
    ),
]


@pytest.mark.asyncio
async def test_allow_session_never_forwards_cli_suggestions() -> None:
    adapter, session = _turn_adapter()

    bash = await _ask(
        adapter,
        session,
        "Bash",
        {"command": "ls"},
        ApprovalDecision.ALLOW_SESSION,
        suggestions=_BROAD_SUGGESTIONS,
    )
    assert _wire(bash) == _EXACT_LS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name,tool_input",
    [
        # acceptEdits leaves these to the CLI: a path rule would approve any
        # later edit of the file, a directory every file under it.
        ("Edit", {"file_path": "/other/a.py", "old_string": "a", "new_string": "b"}),
        ("Write", {"file_path": "/other/a.py", "content": "x"}),
        ("MultiEdit", {"file_path": "/other/a.py", "edits": []}),
        ("NotebookEdit", {"notebook_path": "/other/a.ipynb", "new_source": ""}),
        ("WebFetch", {"url": "https://example.com", "prompt": "x"}),
        # The grant pins the whole call; a rule naming only the command does not.
        ("Bash", {"command": "ls", "timeout": 5}),
        ("Bash", {"command": "ls", "run_in_background": True}),
        # The CLI reads ``*`` in a rule as a wildcard.
        ("Bash", {"command": "rm *.log"}),
    ],
)
async def test_allow_session_sends_no_cli_rule_unless_exact(
    tool_name: str, tool_input: dict[str, Any]
) -> None:
    adapter, session = _turn_adapter()

    result = await _ask(
        adapter,
        session,
        tool_name,
        tool_input,
        ApprovalDecision.ALLOW_SESSION,
        suggestions=_BROAD_SUGGESTIONS,
    )
    assert _wire(result) is None
    # The adapter's own grant covers the exact call; a different one still asks.
    again = await adapter._can_use_tool(
        tool_name, dict(tool_input), SimpleNamespace(tool_use_id="tool-2", suggestions=[])
    )
    assert isinstance(again, PermissionResultAllow)
    assert adapter._event_q.empty()
    other = await _ask(
        adapter,
        session,
        tool_name,
        {**tool_input, "extra": 1},
        ApprovalDecision.ALLOW_ONCE,
    )
    assert _wire(other) is None


@pytest.mark.asyncio
async def test_allow_once_is_a_one_time_allow() -> None:
    adapter, session = _turn_adapter()
    for _ in range(2):
        result = await _ask(
            adapter, session, "Bash", {"command": "ls"}, ApprovalDecision.ALLOW_ONCE
        )
        assert _wire(result) is None
    assert adapter._session_grants == set()


def test_permission_result_fallback_without_the_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", None)
    adapter = ClaudeAdapter()
    updates = [
        PermissionUpdate(
            type="addRules",
            rules=[PermissionRuleValue(tool_name="Bash", rule_content="ls")],
            behavior="allow",
            destination="session",
        )
    ]
    assert adapter._to_permission_result(
        ApprovalDecision.ALLOW_SESSION, updated_permissions=updates
    ) == {"behavior": "allow", "updatedPermissions": _EXACT_LS}
    assert adapter._to_permission_result(
        ApprovalDecision.ALLOW_ONCE, updated_permissions=updates
    ) == {"behavior": "allow"}
    assert adapter._to_permission_result(ApprovalDecision.DENY) == {
        "behavior": "deny",
        "message": "denied",
        "interrupt": False,
    }


# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------


async def _probe(config: HarnessConfiguration) -> tuple[HarnessCapabilities, ClaudeReleaseRecord]:
    del config
    release = match_release(
        sdk_version="0.2.176",
        cli_version="2.1.316",
        cli_source="bundled",
        platform="linux",
    )
    return release.to_harness_capabilities(), release


def _launch() -> LaunchSnapshot:
    return LaunchSnapshot(
        harness_version="0.2.176+cli-2.1.316",
        working_directory="/tmp",
        adapter_version="2026.8.5",
        capabilities=HarnessCapabilities(kind=HarnessKind.CLAUDE, version="0.2.176+cli-2.1.316"),
    )


class _Client:
    def __init__(self, options: Any) -> None:
        self.options = options

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None


async def _open(
    monkeypatch: pytest.MonkeyPatch,
    config: HarnessConfiguration,
    *,
    resume: bool,
    in_turn: bool = True,
) -> tuple[Any, HarnessSession]:
    """Start or resume with ``config``; the SDK options and the session.

    ``in_turn`` leaves a turn active, so the options' hook decides as it does
    inside one.
    """
    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", _probe)
    clients: list[_Client] = []

    def factory(options: Any) -> _Client:
        clients.append(_Client(options))
        return clients[-1]

    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(config)
    if resume:
        session = await adapter.resume(
            ResumeSessionRequest(
                conversation_id=uuid4(),
                binding_id=uuid4(),
                configuration=config,
                native_session_id="claude-resume",
                launch=_launch(),
            )
        )
    else:
        session = await adapter.start(
            StartSessionRequest(
                conversation_id=uuid4(),
                binding_id=uuid4(),
                configuration=config,
                launch=_launch(),
            )
        )
    await adapter.close(session)
    if in_turn:
        # The hook decides by mode only inside a turn; outside one it denies all.
        adapter._normalizer.begin_turn(uuid4())  # pyright: ignore[reportPrivateUsage]
    return clients[0].options, session


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize(
    "mode,yolo,permission_mode",
    [
        (None, False, "default"),
        # An empty mode is the default, as it is to the proxy.
        ("", False, "default"),
        ("default", False, "default"),
        ("acceptEdits", False, "acceptEdits"),
        ("plan", False, "plan"),
        (None, True, "bypassPermissions"),
        ("", True, "bypassPermissions"),
        ("default", True, "bypassPermissions"),
    ],
)
async def test_configured_mode_is_the_sdk_permission_mode(
    monkeypatch: pytest.MonkeyPatch,
    mode: str | None,
    yolo: bool,
    permission_mode: str,
    resume: bool,
) -> None:
    config = HarnessConfiguration(
        kind=HarnessKind.CLAUDE, working_directory="/tmp", mode=mode, yolo=yolo
    )
    options, session = await _open(monkeypatch, config, resume=resume)
    assert options.permission_mode == permission_mode
    assert session.mode == mode


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize(
    "mode,yolo",
    [
        ("bypassPermissions", False),
        ("dontAsk", False),
        (" ", False),
        ("acceptEdits", True),
        ("plan", True),
        ("bypassPermissions", True),
    ],
)
async def test_unsupported_mode_is_rejected_at_start_and_resume(
    monkeypatch: pytest.MonkeyPatch, mode: str, yolo: bool, resume: bool
) -> None:
    config = HarnessConfiguration(
        kind=HarnessKind.CLAUDE, working_directory="/tmp", mode=mode, yolo=yolo
    )
    with pytest.raises(DomainError) as exc:
        await _open(monkeypatch, config, resume=resume)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert exc.value.details == {"mode": mode}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,edits_asked", [("default", True), ("acceptEdits", False)])
async def test_accept_edits_leaves_file_edits_to_the_cli(
    monkeypatch: pytest.MonkeyPatch, mode: str, edits_asked: bool
) -> None:
    monkeypatch.setattr("tth_claude.harness.rtk_hook.rtk_updated_input", _no_rewrite)
    config = HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/tmp", mode=mode)
    options, _ = await _open(monkeypatch, config, resume=False)
    hook = options.hooks["PreToolUse"][0].hooks[0]

    async def decision(tool_name: str, tool_input: dict[str, Any]) -> object:
        output = await hook({"tool_name": tool_name, "tool_input": tool_input}, "tool-1", None)
        return output["hookSpecificOutput"].get("permissionDecision")

    for tool_name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        assert (await decision(tool_name, {"file_path": "/tmp/a"}) == "ask") is edits_asked
    assert await decision("Bash", {"command": "ls"}) == "ask"
    assert await decision("Read", {"file_path": "/tmp/a"}) == "ask"


@pytest.mark.asyncio
async def test_accept_edits_denies_file_edits_outside_a_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI accepts these edits without ``can_use_tool``: only the hook guards them."""
    monkeypatch.setattr("tth_claude.harness.rtk_hook.rtk_updated_input", _no_rewrite)
    config = HarnessConfiguration(
        kind=HarnessKind.CLAUDE, working_directory="/tmp", mode="acceptEdits"
    )
    options, _ = await _open(monkeypatch, config, resume=False, in_turn=False)
    hook = options.hooks["PreToolUse"][0].hooks[0]
    for tool_name in ("Write", "Edit", "Read"):
        output = await hook(
            {"tool_name": tool_name, "tool_input": {"file_path": "/tmp/a"}}, "t", None
        )
        assert output["hookSpecificOutput"]["permissionDecision"] == "deny", tool_name


@pytest.mark.asyncio
async def test_plan_mode_denies_changing_tools_without_asking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tth_claude.harness.rtk_hook.rtk_updated_input", _no_rewrite)
    config = HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/tmp", mode="plan")
    options, _ = await _open(monkeypatch, config, resume=False)
    hook = options.hooks["PreToolUse"][0].hooks[0]

    async def decision(tool_name: str) -> object:
        output = await hook({"tool_name": tool_name, "tool_input": {}}, "tool-1", None)
        return output["hookSpecificOutput"].get("permissionDecision")

    for tool_name in ("Bash", "Write", "Edit", "NotebookEdit", "Task", "ExitPlanMode", "mcp__x__y"):
        assert await decision(tool_name) == "deny", tool_name
    for tool_name in ("Read", "Grep", "Glob", "WebSearch"):
        assert await decision(tool_name) == "ask", tool_name


async def _no_rewrite(tool_input: dict[str, Any]) -> dict[str, Any] | None:
    del tool_input
    return None


@pytest.mark.asyncio
async def test_cancel_marks_the_turn_interrupted() -> None:
    adapter, session = _turn_adapter()
    result = await _ask(adapter, session, "Bash", {"command": "ls"}, ApprovalDecision.CANCEL)
    assert getattr(result, "interrupt", None) is True
    # The CLI's error result for the interrupted turn then ends it as interrupted.
    assert adapter._normalizer._interrupt_requested is True
