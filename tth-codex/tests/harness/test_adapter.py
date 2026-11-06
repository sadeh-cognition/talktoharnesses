"""Codex adapter unit tests with a fake public SDK surface."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from types import SimpleNamespace
from uuid import uuid4

import pytest
from tth_types.adapter import (
    HarnessInteractionRequest,
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
    SteerRequest,
    TurnRequest,
)
from tth_types.enums import (
    ApprovalDecision,
    ErrorCode,
    FileOperation,
    HarnessKind,
    InteractionKind,
)
from tth_types.errors import DomainError
from tth_types.events import (
    HarnessEvent,
    TurnCompletedPayload,
    TurnFailedPayload,
)
from tth_types.harness import (
    ApprovalRequestPayload,
    FileApprovalAction,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessMcpHeader,
    HarnessMcpServer,
    HarnessModelInfo,
    HarnessServiceTierInfo,
    InteractionAnswer,
    LaunchSnapshot,
    WorkspaceGrant,
)

from tests.harness.fakes import FakeCodex, harness_config
from tests.releases import launch_snapshot
from tth_codex.harness.adapter import CodexAdapter
from tth_codex.harness.normalizer import CodexNormalizer
from tth_codex.harness.schemas import (
    CodexCommandApprovalParams,
    CodexFileApprovalParams,
    CodexFileChangeEntry,
    CodexUserInputParams,
)


@pytest.mark.asyncio
async def test_start_submit_terminal_without_final_and_steer(
    compatible_codex_probe: None,
) -> None:
    FakeCodex.instances.clear()

    adapter = CodexAdapter(client_factory=FakeCodex)
    caps = await adapter.probe(harness_config())
    assert caps.supports_steer is True
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=harness_config(),
            launch=launch_snapshot(),
        )
    )
    assert session.native_session_id is not None
    assert session.native_session_id.startswith("thread-")
    from openai_codex import ApprovalMode, Sandbox

    assert FakeCodex.instances[0].start_kwargs["approval_mode"] is ApprovalMode.auto_review
    assert FakeCodex.instances[0].start_kwargs["sandbox"] is Sandbox.workspace_write
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    assert session.effort == "high"
    effort = FakeCodex.instances[0].threads[0].handles[0].options["effort"]
    assert effort.value == "high"  # type: ignore[attr-defined]
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="more"))
    # Drain until terminal.
    events: list[HarnessEvent | HarnessInteractionRequest] = []
    async for item in adapter.events(session):
        events.append(item)
        if isinstance(item, TurnCompletedPayload):
            break
    completed = next(e for e in events if isinstance(e, TurnCompletedPayload))
    assert completed.has_assistant_message is False
    await adapter.close(session)
    assert FakeCodex.instances[0].closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [None, "gpt-configured"])
async def test_turn_model_override_is_undone_on_the_next_turn(
    compatible_codex_probe: None, configured: str | None
) -> None:
    """Codex keeps a turn's model, so the next plain turn names the baseline."""
    FakeCodex.instances.clear()

    config = harness_config().model_copy(update={"model": configured})
    adapter = CodexAdapter(client_factory=FakeCodex)
    await adapter.probe(config)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=launch_snapshot(),
        )
    )

    async def turn(model: str | None) -> None:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi", model=model))
        async for item in adapter.events(session):
            if isinstance(item, TurnCompletedPayload):
                return

    for model in ("gpt-override", "gpt-override", None, None):
        await turn(model)

    baseline = configured or "gpt-default"
    handles = FakeCodex.instances[0].threads[0].handles
    assert [handle.options.get("model") for handle in handles] == [
        "gpt-override",
        None,
        baseline,
        None,
    ]
    assert session.session_model == baseline
    await adapter.close(session)


@pytest.mark.asyncio
async def test_resume_switches_back_from_a_leftover_override(
    compatible_codex_probe: None,
) -> None:
    """A thread whose last turn named an override resumes on the model the proxy
    recorded for the session, so plain turns name none."""
    FakeCodex.instances.clear()

    adapter = CodexAdapter(client_factory=FakeCodex)
    await adapter.probe(harness_config())
    session = await adapter.resume(
        ResumeSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=harness_config(),
            native_session_id="thread-1",
            launch=launch_snapshot(),
            session_model="gpt-recorded",
        )
    )
    assert session.session_model == "gpt-recorded"
    for _ in range(2):
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
        async for item in adapter.events(session):
            if isinstance(item, TurnCompletedPayload):
                break
    assert FakeCodex.instances[0].resume_models == ["gpt-recorded"]
    handles = FakeCodex.instances[0].threads[0].handles
    assert [handle.options.get("model") for handle in handles] == [None, None]
    await adapter.close(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("service_tier", ["priority", None])
async def test_start_and_resume_run_on_the_configured_service_tier(
    monkeypatch: pytest.MonkeyPatch, service_tier: str | None
) -> None:
    """The tier is a thread setting: Codex keeps it for every later turn."""
    FakeCodex.instances.clear()

    async def fake_probe(config: HarnessConfiguration):
        from tth_codex.harness.compatibility import match_release

        release = match_release(sdk_version="0.163.0", runtime_version="0.163.0", platform="linux")
        return release.to_harness_capabilities(), release

    monkeypatch.setattr("tth_codex.harness.adapter.probe_codex", fake_probe)
    configuration = harness_config().model_copy(update={"service_tier": service_tier})
    adapter = CodexAdapter(client_factory=FakeCodex)
    await adapter.probe(configuration)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=configuration,
            launch=launch_snapshot(),
        )
    )
    assert FakeCodex.instances[0].start_kwargs["service_tier"] == service_tier
    await adapter.close(session)

    resumer = CodexAdapter(client_factory=FakeCodex)
    await resumer.probe(configuration)
    resumed = await resumer.resume(
        ResumeSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=configuration,
            native_session_id="thread-1",
            launch=launch_snapshot(),
        )
    )
    assert FakeCodex.instances[-1].resume_service_tiers == [service_tier]
    await resumer.close(resumed)


@pytest.mark.asyncio
async def test_start_and_every_resume_attempt_carry_the_workspace_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the session's sandbox policy grants reaches every thread Codex
    opens for it, the resume retried on the configured model included."""
    FakeCodex.instances.clear()

    async def fake_probe(config: HarnessConfiguration):
        from tth_codex.harness.compatibility import match_release

        release = match_release(sdk_version="0.163.0", runtime_version="0.163.0", platform="linux")
        return release.to_harness_capabilities(), release

    monkeypatch.setattr("tth_codex.harness.adapter.probe_codex", fake_probe)
    monkeypatch.setattr(FakeCodex, "refused_models", frozenset({"gpt-retired"}))
    grant = WorkspaceGrant(
        writable=("/w/project", "/w/sdk"),
        git_directories=("/r/sdk/.git", "/r/sdk/.git/worktrees/sdk"),
    )
    configuration = harness_config()
    adapter = CodexAdapter(client_factory=FakeCodex)
    await adapter.probe(configuration)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=configuration,
            launch=launch_snapshot(),
            workspace_grant=grant,
        )
    )
    assert FakeCodex.instances[0].start_kwargs["workspace_grant"] == grant
    await adapter.close(session)

    resumer = CodexAdapter(client_factory=FakeCodex)
    await resumer.probe(configuration)
    resumed = await resumer.resume(
        ResumeSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=configuration,
            native_session_id="thread-1",
            launch=launch_snapshot(),
            session_model="gpt-retired",
            workspace_grant=grant,
        )
    )
    assert FakeCodex.instances[-1].resume_grants == [grant, grant]
    await resumer.close(resumed)


def _tiered_probe(release_caps_models: tuple[HarnessModelInfo, ...]):
    async def fake_probe(config: HarnessConfiguration):
        from tth_codex.harness.compatibility import match_release

        release = match_release(sdk_version="0.163.0", runtime_version="0.163.0", platform="linux")
        caps = release.to_harness_capabilities().model_copy(update={"models": release_caps_models})
        return caps, release

    return fake_probe


_FAST = HarnessServiceTierInfo(id="priority", label="Fast")
_TIERED_MODELS = (
    HarnessModelInfo(id="gpt-fast", service_tiers=(_FAST,)),
    HarnessModelInfo(id="gpt-plain", service_tiers=()),
)


@pytest.mark.asyncio
async def test_a_turn_model_without_the_threads_tier_is_refused_up_front(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeCodex.instances.clear()
    monkeypatch.setattr("tth_codex.harness.adapter.probe_codex", _tiered_probe(_TIERED_MODELS))
    config = harness_config().model_copy(update={"model": "gpt-fast", "service_tier": "priority"})
    adapter = CodexAdapter(client_factory=FakeCodex)
    await adapter.probe(config)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=launch_snapshot(),
        )
    )
    with pytest.raises(DomainError) as exc:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi", model="gpt-plain"))
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert exc.value.details == {"model": "gpt-plain", "service_tier": "priority"}
    assert not FakeCodex.instances[0].threads[0].handles
    # A model the probe did not list is left to Codex.
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi", model="gpt-unlisted"))
    await adapter.close(session)


@pytest.mark.asyncio
async def test_resume_skips_a_recorded_model_without_the_threads_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeCodex.instances.clear()
    monkeypatch.setattr("tth_codex.harness.adapter.probe_codex", _tiered_probe(_TIERED_MODELS))
    config = harness_config().model_copy(update={"model": "gpt-fast", "service_tier": "priority"})
    adapter = CodexAdapter(client_factory=FakeCodex)
    await adapter.probe(config)
    session = await adapter.resume(
        ResumeSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            native_session_id="thread-1",
            launch=launch_snapshot(),
            session_model="gpt-plain",
        )
    )
    assert FakeCodex.instances[0].resume_models == ["gpt-fast"]
    assert FakeCodex.instances[0].resume_service_tiers == ["priority"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_resume_keeps_the_reported_model_when_codex_refuses_the_recorded_one(
    compatible_codex_probe: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded model Codex retired would fail every plain turn, so the thread
    resumes on the configured model and the resume records what it reports."""
    FakeCodex.instances.clear()
    monkeypatch.setattr(FakeCodex, "refused_models", frozenset({"gpt-retired"}))

    adapter = CodexAdapter(client_factory=FakeCodex)
    await adapter.probe(harness_config())
    session = await adapter.resume(
        ResumeSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=harness_config(),
            native_session_id="thread-1",
            launch=launch_snapshot(),
            session_model="gpt-retired",
        )
    )
    # The fake thread reports "gpt-default" when resumed without a model.
    assert FakeCodex.instances[0].resume_models == ["gpt-retired", None]
    assert session.session_model == "gpt-default"
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    async for item in adapter.events(session):
        if isinstance(item, TurnCompletedPayload):
            break
    handles = FakeCodex.instances[0].threads[-1].handles
    assert [handle.options.get("model") for handle in handles] == [None]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_two_conversations_isolated(
    compatible_codex_probe: None,
) -> None:
    FakeCodex.instances.clear()

    a1 = CodexAdapter(client_factory=FakeCodex)
    a2 = CodexAdapter(client_factory=FakeCodex)
    await a1.probe(harness_config())
    await a2.probe(harness_config())
    s1 = await a1.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=harness_config(),
            launch=launch_snapshot(),
        )
    )
    s2 = await a2.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=harness_config(),
            launch=launch_snapshot(),
        )
    )
    assert s1.native_session_id != s2.native_session_id
    assert FakeCodex.instances[0] is not FakeCodex.instances[1]
    await a1.close(s1)
    await a2.close(s2)


@pytest.mark.asyncio
async def test_stream_approval_notification_fails_closed(
    compatible_codex_probe: None,
) -> None:
    adapter = CodexAdapter(client_factory=FakeCodex)
    await adapter.probe(harness_config())
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=harness_config(),
            launch=launch_snapshot(),
        )
    )
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    assert adapter._thread is not None
    handle = adapter._thread.handles[0]
    handle.events.append(
        {
            "method": "approvalRequest",
            "request_id": "approval-1",
            "thread_id": session.native_session_id or "",
        }
    )

    async def _drain() -> list[HarnessEvent | HarnessInteractionRequest]:
        return [item async for item in adapter.events(session)]

    events = await asyncio.wait_for(_drain(), timeout=2.0)
    failed = next(event for event in events if isinstance(event, TurnFailedPayload))
    assert failed.turn_id == turn_id
    assert failed.error_code == ErrorCode.UNSUPPORTED_NATIVE_EVENT.value

    with pytest.raises(DomainError) as exc:
        await adapter.answer_interaction(
            session,
            InteractionAnswer(
                interaction_id=uuid4(),
                decision=ApprovalDecision.ALLOW_ONCE,
            ),
        )
    assert exc.value.code is ErrorCode.INVALID_STATE
    await adapter.close(session)


async def test_brokered_approval_handler_awaits_answer(
    broker: tuple[CodexAdapter, HarnessSession],
) -> None:
    adapter, session = broker

    async def _answer_when_requested() -> None:
        async for item in adapter.events(session):
            if isinstance(item, HarnessInteractionRequest):
                await adapter.answer_interaction(
                    session,
                    InteractionAnswer(
                        interaction_id=item.payload.interaction_id,
                        decision=ApprovalDecision.ALLOW_ONCE,
                    ),
                )
                return

    answer_task = asyncio.create_task(_answer_when_requested())
    result = await asyncio.to_thread(
        adapter._approval_handler,
        "item/commandExecution/requestApproval",
        {
            "kind": "command",
            "threadId": session.native_session_id,
            "turnId": "turn-1",
            "itemId": "cmd-1",
            "command": ["echo", "hi"],
            "cwd": "/tmp",
            "reason": "test",
        },
    )
    await asyncio.wait_for(answer_task, timeout=2.0)
    assert result == {"decision": "accept"}


async def test_brokered_user_input_handler_awaits_structured_answers(
    broker: tuple[CodexAdapter, HarnessSession],
) -> None:
    adapter, session = broker

    async def _answer_when_requested() -> None:
        async for item in adapter.events(session):
            if isinstance(item, HarnessInteractionRequest):
                assert item.payload.kind is InteractionKind.STRUCTURED_QUESTION
                await adapter.answer_interaction(
                    session,
                    InteractionAnswer(
                        interaction_id=item.payload.interaction_id,
                        answers={"scope": ["All surfaces"]},
                    ),
                )
                return

    answer_task = asyncio.create_task(_answer_when_requested())
    result = await asyncio.to_thread(
        adapter._approval_handler,
        "item/tool/requestUserInput",
        {
            "threadId": session.native_session_id,
            "turnId": "turn-1",
            "itemId": "question-1",
            # Codex 0.159 sends it with every request.
            "isBlocking": False,
            "questions": [
                {
                    "id": "scope",
                    "header": "Scope",
                    "question": "Where should it appear?",
                    "options": [{"label": "All surfaces", "description": "Show everywhere"}],
                    "isOther": True,
                    "isSecret": True,
                }
            ],
        },
    )
    await asyncio.wait_for(answer_task, timeout=2.0)
    assert result == {
        "answers": {
            "scope": {"answers": ["All surfaces"]},
        }
    }


def test_normalizer_rejects_unknown_field() -> None:
    normalizer = CodexNormalizer()
    normalizer.set_session("t1")
    normalizer.begin_turn(uuid4())
    with pytest.raises(ValueError):
        normalizer.on_notification(
            {
                "method": "agentMessageDelta",
                "thread_id": "t1",
                "turn_id": "u1",
                "item_id": "i1",
                "delta": "hi",
                "extra": "nope",
            }
        )


def test_normalizer_skips_persisted_delta_with_matching_sequence_key() -> None:
    normalizer = CodexNormalizer()
    normalizer.set_session("t1")
    normalizer.import_seen(frozenset(), frozenset({"msg:i1:1"}))
    normalizer.begin_turn(uuid4())
    first = normalizer.on_notification(
        {
            "method": "agentMessageDelta",
            "thread_id": "t1",
            "turn_id": "u1",
            "item_id": "i1",
            "delta": "replayed",
        }
    )
    second = normalizer.on_notification(
        {
            "method": "agentMessageDelta",
            "thread_id": "t1",
            "turn_id": "u1",
            "item_id": "i1",
            "delta": "new",
        }
    )
    assert first == []
    assert any(getattr(event, "text", None) == "new" for event in second)


def test_coerce_public_slotted_notifications() -> None:
    from openai_codex.generated.v2_all import (
        AgentMessageDeltaNotification,
        AgentMessageThreadItem,
        ItemCompletedNotification,
        ItemStartedNotification,
        ReasoningTextDeltaNotification,
        ThreadItem,
        ThreadTokenUsageUpdatedNotification,
        Turn,
        TurnCompletedNotification,
        TurnStartedNotification,
        TurnStatus,
    )
    from openai_codex.models import Notification

    adapter = CodexAdapter(client_factory=FakeCodex)
    turn = Turn(id="turn-1", items=[], items_view=None, status=TurnStatus.completed)
    item = ThreadItem(root=AgentMessageThreadItem(id="item-1", text="hello", type="agentMessage"))
    notifications = [
        Notification(
            method="turn/started",
            payload=TurnStartedNotification(thread_id="thread-1", turn=turn),
        ),
        Notification(
            method="item/started",
            payload=ItemStartedNotification(
                item=item,
                started_at_ms=1,
                thread_id="thread-1",
                turn_id="turn-1",
            ),
        ),
        Notification(
            method="item/agentMessage/delta",
            payload=AgentMessageDeltaNotification(
                delta="hello",
                item_id="item-1",
                thread_id="thread-1",
                turn_id="turn-1",
            ),
        ),
        Notification(
            method="item/reasoning/textDelta",
            payload=ReasoningTextDeltaNotification(
                content_index=0,
                delta="thinking",
                item_id="reason-1",
                thread_id="thread-1",
                turn_id="turn-1",
            ),
        ),
        Notification(
            method="item/completed",
            payload=ItemCompletedNotification(
                completed_at_ms=2,
                item=item,
                thread_id="thread-1",
                turn_id="turn-1",
            ),
        ),
        Notification(
            method="thread/tokenUsage/updated",
            payload=ThreadTokenUsageUpdatedNotification.model_validate(
                {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "tokenUsage": {
                        "last": {
                            "inputTokens": 10,
                            "cachedInputTokens": 4,
                            "outputTokens": 3,
                            "reasoningOutputTokens": 2,
                            "totalTokens": 13,
                        },
                        "total": {
                            "inputTokens": 100,
                            "cachedInputTokens": 40,
                            "outputTokens": 30,
                            "reasoningOutputTokens": 20,
                            "totalTokens": 130,
                        },
                    },
                }
            ),
        ),
        Notification(
            method="turn/completed",
            payload=TurnCompletedNotification(thread_id="thread-1", turn=turn),
        ),
    ]
    methods: list[str] = []
    for note in notifications:
        coerced = adapter._coerce_notification(note)
        assert coerced is not None
        methods.append(coerced["method"])
    assert methods == [
        "turnStarted",
        "itemStarted",
        "agentMessageDelta",
        "reasoningDelta",
        "itemCompleted",
        "tokenUsageUpdated",
        "turnCompleted",
    ]
    usage = adapter._coerce_notification(notifications[-2])
    assert usage is not None
    assert usage["usage"] == {
        "input_tokens": 10,
        "output_tokens": 3,
        "total_tokens": 13,
        "cached_input_tokens": 4,
    }


def test_command_item_is_named_as_a_tool_and_carries_its_command_as_an_argument() -> None:
    from openai_codex.generated.v2_all import (
        CommandExecutionThreadItem,
        ItemStartedNotification,
        ThreadItem,
    )
    from openai_codex.models import Notification
    from tth_types.events import ToolCompletedPayload, ToolRequestedPayload, ToolStartedPayload

    command = "/bin/bash -lc 'rg -n secret-token agentbahn/workflows'"
    item = ThreadItem(
        root=CommandExecutionThreadItem.model_validate(
            {
                "id": "cmd-1",
                "type": "commandExecution",
                "command": command,
                "commandActions": [],
                "cwd": "/work",
                "status": "inProgress",
            }
        )
    )
    adapter = CodexAdapter(client_factory=FakeCodex)
    coerced = adapter._coerce_notification(
        Notification(
            method="item/started",
            payload=ItemStartedNotification(
                item=item, started_at_ms=1, thread_id="thread-1", turn_id="turn-1"
            ),
        )
    )
    assert coerced is not None
    assert coerced["title"] is None
    assert coerced["command"] == command

    normalizer = CodexNormalizer()
    normalizer.set_redaction_patterns(["secret-token"])
    normalizer.set_session("thread-1")
    normalizer.begin_turn(uuid4())
    started = normalizer.on_notification(coerced)
    requested = next(e for e in started if isinstance(e, ToolRequestedPayload))
    assert requested.tool_name == "commandExecution"
    assert requested.arguments == {"command": "/bin/bash -lc 'rg -n *** agentbahn/workflows'"}
    assert [e.tool_name for e in started if isinstance(e, ToolStartedPayload)] == [
        "commandExecution"
    ]

    completed = normalizer.on_notification(
        {
            "method": "itemCompleted",
            "thread_id": "thread-1",
            "turn_id": "turn-1",
            "item_id": "cmd-1",
            "item_type": "command",
            "status": "completed",
        }
    )
    assert [e.tool_name for e in completed if isinstance(e, ToolCompletedPayload)] == [
        "commandExecution"
    ]


@pytest.mark.parametrize("native_type", ["commandExecution", "fileChange"])
def test_declined_item_completes_as_a_failure(native_type: str) -> None:
    """A denied approval ends its item ``declined``; the tool never ran."""
    from openai_codex.generated.v2_all import (
        CommandExecutionThreadItem,
        FileChangeThreadItem,
        ItemCompletedNotification,
        ItemStartedNotification,
        ThreadItem,
    )
    from openai_codex.models import Notification
    from tth_types.enums import ToolOutcome
    from tth_types.events import ToolCompletedPayload

    def item(status: str) -> ThreadItem:
        if native_type == "commandExecution":
            return ThreadItem(
                root=CommandExecutionThreadItem.model_validate(
                    {
                        "id": "item-1",
                        "type": native_type,
                        "command": "python3 -c pass",
                        "commandActions": [],
                        "cwd": "/work",
                        "status": status,
                    }
                )
            )
        return ThreadItem(
            root=FileChangeThreadItem.model_validate(
                {"id": "item-1", "type": native_type, "changes": [], "status": status}
            )
        )

    adapter = CodexAdapter(client_factory=FakeCodex)
    normalizer = CodexNormalizer()
    normalizer.set_session("thread-1")
    normalizer.begin_turn(uuid4())
    started = adapter._coerce_notification(
        Notification(
            method="item/started",
            payload=ItemStartedNotification(
                item=item("inProgress"), started_at_ms=1, thread_id="thread-1", turn_id="turn-1"
            ),
        )
    )
    assert started is not None
    normalizer.on_notification(started)
    completed = adapter._coerce_notification(
        Notification(
            method="item/completed",
            payload=ItemCompletedNotification(
                item=item("declined"), completed_at_ms=2, thread_id="thread-1", turn_id="turn-1"
            ),
        )
    )
    assert completed is not None

    events = normalizer.on_notification(completed)

    assert [e.outcome for e in events if isinstance(e, ToolCompletedPayload)] == [
        ToolOutcome.FAILURE
    ]


def test_normalizer_accumulates_per_request_usage_into_the_turn_total() -> None:
    """Codex reports each request's tokens; canonical usage is the turn's."""
    from tth_types.events import UsageUpdatedPayload

    normalizer = CodexNormalizer()
    normalizer.set_session("t1")
    turn = uuid4()
    normalizer.begin_turn(turn)

    def report(input_tokens: int, output_tokens: int) -> Sequence[object]:
        return normalizer.on_notification(
            {
                "method": "tokenUsageUpdated",
                "thread_id": "t1",
                "turn_id": "u1",
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                    "cached_input_tokens": 0,
                },
            }
        )

    assert report(10, 3) == [
        UsageUpdatedPayload(
            turn_id=turn,
            input_tokens=10,
            output_tokens=3,
            total_tokens=13,
            cached_input_tokens=0,
        )
    ]
    assert report(20, 5) == [
        UsageUpdatedPayload(
            turn_id=turn,
            input_tokens=30,
            output_tokens=8,
            total_tokens=38,
            cached_input_tokens=0,
        )
    ]

    # A new turn starts its own total rather than continuing the last one.
    successor = uuid4()
    normalizer.begin_turn(successor)
    assert report(7, 1) == [
        UsageUpdatedPayload(
            turn_id=successor,
            input_tokens=7,
            output_tokens=1,
            total_tokens=8,
            cached_input_tokens=0,
        )
    ]


def test_normalizer_measures_the_turn_against_the_threads_running_total() -> None:
    """Codex counts per thread; the turn's total is the thread's growth."""
    from tth_types.events import UsageUpdatedPayload

    normalizer = CodexNormalizer()
    normalizer.set_session("t1")
    turn = uuid4()
    normalizer.begin_turn(turn)

    def report(last: tuple[int, int], total: tuple[int, int]) -> Sequence[object]:
        return normalizer.on_notification(
            {
                "method": "tokenUsageUpdated",
                "thread_id": "t1",
                "turn_id": "u1",
                "usage": {
                    "input_tokens": last[0],
                    "output_tokens": last[1],
                    "total_tokens": last[0] + last[1],
                    "cached_input_tokens": 0,
                },
                "thread_total": {
                    "input_tokens": total[0],
                    "output_tokens": total[1],
                    "total_tokens": total[0] + total[1],
                    "cached_input_tokens": 0,
                },
            }
        )

    # The thread already spent 100/20 on an earlier turn, so this turn's first
    # reading counts only what its own first request spent.
    assert report((10, 3), (110, 23)) == [
        UsageUpdatedPayload(
            turn_id=turn,
            input_tokens=10,
            output_tokens=3,
            total_tokens=13,
            cached_input_tokens=0,
        )
    ]
    # A reading is the turn's total so far, so a notification that never
    # arrived (the 20/5 request below) cannot be double-counted or lost.
    assert report((40, 9), (170, 37)) == [
        UsageUpdatedPayload(
            turn_id=turn,
            input_tokens=70,
            output_tokens=17,
            total_tokens=87,
            cached_input_tokens=0,
        )
    ]
    # A replayed notification repeats what the turn already reported rather
    # than adding to it.
    assert report((40, 9), (170, 37)) == [
        UsageUpdatedPayload(
            turn_id=turn,
            input_tokens=70,
            output_tokens=17,
            total_tokens=87,
            cached_input_tokens=0,
        )
    ]

    # A new turn takes its own baseline from the thread's running total.
    successor = uuid4()
    normalizer.begin_turn(successor)
    assert report((7, 1), (177, 38)) == [
        UsageUpdatedPayload(
            turn_id=successor,
            input_tokens=7,
            output_tokens=1,
            total_tokens=8,
            cached_input_tokens=0,
        )
    ]


def test_normalizer_reasoning_tool_and_turn_completed_variants() -> None:
    from tth_types.events import (
        ReasoningDeltaPayload,
        ReasoningStartedPayload,
        ToolCompletedPayload,
        ToolRequestedPayload,
        TurnCompletedPayload,
        TurnFailedPayload,
        TurnInterruptedPayload,
        UsageUpdatedPayload,
    )

    normalizer = CodexNormalizer()
    normalizer.set_session("t1")
    turn = uuid4()
    normalizer.begin_turn(turn)

    reasoning = normalizer.on_notification(
        {
            "method": "reasoningDelta",
            "thread_id": "t1",
            "turn_id": "u1",
            "item_id": "r1",
            "delta": "think",
        }
    )
    assert any(isinstance(e, ReasoningStartedPayload) for e in reasoning)
    assert any(isinstance(e, ReasoningDeltaPayload) for e in reasoning)

    started = normalizer.on_notification(
        {
            "method": "itemStarted",
            "thread_id": "t1",
            "turn_id": "u1",
            "item_id": "tool-1",
            "item_type": "command",
            "title": "shell",
        }
    )
    assert any(isinstance(e, ToolRequestedPayload) for e in started)
    completed = normalizer.on_notification(
        {
            "method": "itemCompleted",
            "thread_id": "t1",
            "turn_id": "u1",
            "item_id": "tool-1",
            "item_type": "command",
            "status": "failed",
        }
    )
    assert any(
        isinstance(e, ToolCompletedPayload) and e.outcome.value == "failure" for e in completed
    )

    usage = normalizer.on_notification(
        {
            "method": "tokenUsageUpdated",
            "thread_id": "t1",
            "turn_id": "u1",
            "usage": {
                "input_tokens": 1,
                "output_tokens": 2,
                "total_tokens": 3,
                "cached_input_tokens": 0,
            },
        }
    )
    assert usage == [
        UsageUpdatedPayload(
            turn_id=turn,
            input_tokens=1,
            output_tokens=2,
            total_tokens=3,
            cached_input_tokens=0,
        )
    ]

    terminal = normalizer.on_notification(
        {
            "method": "turnCompleted",
            "thread_id": "t1",
            "turn_id": "u1",
            "status": "completed",
            "final_response": "done",
        }
    )
    assert any(isinstance(e, TurnCompletedPayload) for e in terminal)

    normalizer.begin_turn(uuid4())
    interrupted = normalizer.on_notification(
        {
            "method": "turnCompleted",
            "thread_id": "t1",
            "turn_id": "u2",
            "status": "interrupted",
        }
    )
    assert any(isinstance(e, TurnInterruptedPayload) for e in interrupted)

    normalizer.begin_turn(uuid4())
    failed = normalizer.on_notification(
        {
            "method": "turnCompleted",
            "thread_id": "t1",
            "turn_id": "u3",
            "status": "failed",
            "error_message": "boom",
        }
    )
    assert any(isinstance(e, TurnFailedPayload) for e in failed)

    # Resync / no-session / mismatch / fail_active_turn edges.
    normalizer.set_session("t1", resync=True)
    normalizer.begin_turn(uuid4())
    assert (
        normalizer.on_notification(
            {
                "method": "reasoningDelta",
                "thread_id": "t1",
                "turn_id": "u4",
                "item_id": "r2",
                "delta": "x",
            }
        )
        == []
    )
    with pytest.raises(DomainError):
        CodexNormalizer().on_notification(
            {
                "method": "agentMessageDelta",
                "thread_id": "t1",
                "turn_id": "u1",
                "item_id": "i1",
                "delta": "x",
            }
        )
    normalizer.set_session("t1", resync=False)
    normalizer.begin_turn(uuid4())
    with pytest.raises(DomainError) as mismatch:
        normalizer.on_notification(
            {
                "method": "agentMessageDelta",
                "thread_id": "other",
                "turn_id": "u1",
                "item_id": "i1",
                "delta": "x",
            }
        )
    assert mismatch.value.code is ErrorCode.PROTOCOL_ERROR
    assert normalizer.fail_active_turn(error_code="x", message="y")
    assert normalizer.fail_active_turn(error_code="x", message="y") == []


def test_approval_answers_encode_to_native_results() -> None:
    def answer(decision: ApprovalDecision | None) -> InteractionAnswer:
        return InteractionAnswer(interaction_id=uuid4(), decision=decision)

    command = CodexCommandApprovalParams(command=["ls"])
    assert command.to_native_result(answer(ApprovalDecision.ALLOW_ONCE)) == {"decision": "accept"}
    assert command.to_native_result(answer(ApprovalDecision.ALLOW_SESSION)) == {
        "decision": "acceptForSession"
    }
    assert command.to_native_result(answer(ApprovalDecision.CANCEL)) == {"decision": "cancel"}
    file = CodexFileApprovalParams()
    assert file.to_native_result(answer(ApprovalDecision.DENY)) == {"decision": "decline"}
    # A decision the request never offered fails closed.
    assert file.to_native_result(answer(ApprovalDecision.ALLOW_SESSION)) == {"decision": "decline"}
    assert file.to_native_result(answer(None)) == {"decision": "decline"}


def test_normalizer_on_server_request_command_and_file() -> None:
    normalizer = CodexNormalizer()
    normalizer.set_session("t1")
    normalizer.begin_turn(uuid4())
    command = normalizer.on_server_request(
        CodexCommandApprovalParams(command=["ls", "-la"], reason="list"),
        interaction_id=uuid4(),
    )
    assert command.kind is InteractionKind.APPROVAL
    assert isinstance(command.request, ApprovalRequestPayload)
    assert command.request.tool_name == "commandExecution"
    assert command.request.command_args == ("ls", "-la")
    assert command.request.available_decisions == CodexCommandApprovalParams.offered_decisions
    file_events = normalizer.on_server_request(
        CodexFileApprovalParams(
            files=[CodexFileChangeEntry(path="a.py", kind="edit")],
            reason="edit",
        ),
        interaction_id=uuid4(),
    )
    assert isinstance(file_events.request, ApprovalRequestPayload)
    assert file_events.request.tool_name == "fileChange"
    assert file_events.request.action == FileApprovalAction(
        path="a.py", operation=FileOperation.MODIFY
    )


def test_normalizer_on_server_request_user_input() -> None:
    normalizer = CodexNormalizer()
    normalizer.set_session("t1")
    normalizer.begin_turn(uuid4())
    params = CodexUserInputParams.model_validate(
        {
            "threadId": "t1",
            "turnId": "turn-1",
            "itemId": "question-1",
            "questions": [
                {
                    "id": "scope",
                    "header": "Scope",
                    "question": "Where should it appear?",
                    "options": [{"label": "All surfaces", "description": "Show everywhere"}],
                    "isOther": True,
                    "isSecret": True,
                }
            ],
        }
    )
    event = normalizer.on_server_request(params, interaction_id=uuid4())
    assert event.kind is InteractionKind.STRUCTURED_QUESTION
    assert event.request.questions[0].id == "scope"  # type: ignore[attr-defined]
    assert event.request.questions[0].allow_other is True  # type: ignore[attr-defined]
    assert event.request.questions[0].is_secret is True  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_redaction_seen_helpers_and_ensure_client_start_path() -> None:
    adapter = CodexAdapter(client_factory=FakeCodex)
    adapter.set_redaction_patterns(("SECRET",))
    adapter.import_seen(frozenset({"n1"}), frozenset({"o1"}))
    native, offsets = adapter.export_seen()
    assert "n1" in native and "o1" in offsets

    class _StartClient:
        def __init__(self) -> None:
            self.started = False

        async def start(self) -> None:
            self.started = True

    client = _StartClient()
    adapter._client_factory = lambda: client
    await adapter._ensure_client()
    assert client.started is True
    assert adapter._client is client


def test_codex_settings_modes_and_sandbox_wire_value() -> None:
    from openai_codex import Sandbox

    from tth_codex.harness.adapter import (
        _codex_settings,
        _sandbox_wire_value,
    )

    _, workspace = _codex_settings("workspace-write")
    assert workspace is Sandbox.workspace_write
    _, read_only = _codex_settings("read_only")
    assert read_only is Sandbox.read_only
    _, full = _codex_settings("full-access")
    assert full is Sandbox.full_access
    with pytest.raises(DomainError) as exc:
        _codex_settings("danger-zone")
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    from openai_codex.generated.v2_all import SandboxMode

    assert _sandbox_wire_value(Sandbox.read_only) is SandboxMode.read_only
    assert _sandbox_wire_value("full-access") is SandboxMode.danger_full_access


def test_advertised_codex_modes_map_to_sandboxes() -> None:
    from openai_codex import Sandbox

    from tth_codex.harness.adapter import _codex_settings
    from tth_codex.harness.probe import CODEX_MODES

    assert [_codex_settings(mode.id)[1] for mode in CODEX_MODES] == [
        Sandbox.read_only,
        Sandbox.workspace_write,
        Sandbox.full_access,
    ]


@pytest.mark.parametrize("alias", ("read-only", "workspace-write", "full-access"))
def test_advertised_alias_selects_the_same_sandbox_as_its_canonical_mode(alias: str) -> None:
    from tth_codex.harness.adapter import _codex_settings
    from tth_codex.harness.probe import CODEX_MODE_ALIASES, advertised_codex_modes

    ids = [mode.id for mode in advertised_codex_modes(alias)]
    assert alias in ids and CODEX_MODE_ALIASES[alias] not in ids
    assert _codex_settings(alias)[1] is _codex_settings(CODEX_MODE_ALIASES[alias])[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", (None, "", "default", "read-only", "full_access"))
async def test_probe_accepts_supported_codex_modes(
    compatible_codex_probe: None, mode: str | None
) -> None:
    adapter = CodexAdapter(client_factory=FakeCodex)

    await adapter.probe(harness_config().model_copy(update={"mode": mode}))


@pytest.mark.asyncio
async def test_probe_rejects_unsupported_codex_mode(
    compatible_codex_probe: None,
) -> None:
    adapter = CodexAdapter(client_factory=FakeCodex)

    with pytest.raises(DomainError) as exc:
        await adapter.probe(harness_config().model_copy(update={"mode": "plan"}))

    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert exc.value.details == {"mode": "plan"}


@pytest.mark.asyncio
async def test_build_broker_async_codex_thread_start_and_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tth_codex.harness import adapter as adapter_mod

    started: list[object] = []
    resumed: list[tuple[str, object]] = []

    class _Thread:
        def __init__(self, thread_id: str) -> None:
            self.id = thread_id

    class _Started:
        def __init__(self) -> None:
            self.thread = _Thread("broker-thread")
            self.model = "gpt-test"

    class FakeSyncClient:
        def __init__(self, config: object = None, approval_handler: object = None) -> None:
            self.config = config
            self.approval_handler = approval_handler

    class FakeAsyncClient:
        def __init__(self, config: object = None) -> None:
            def _approval_stub(*_a: object) -> dict[str, object]:
                return {}

            self._sync = FakeSyncClient(config=config, approval_handler=_approval_stub)

        async def thread_start(self, params: object) -> _Started:
            started.append(params)
            return _Started()

        async def thread_resume(self, thread_id: str, params: object) -> SimpleNamespace:
            resumed.append((thread_id, params))
            return SimpleNamespace(model="gpt-test")

    class FakeAsyncCodex:
        pass

    class FakeAsyncThread:
        def __init__(self, parent: object, thread_id: str) -> None:
            self.parent = parent
            self.id = thread_id

    import openai_codex
    import openai_codex.async_client as async_client_mod
    import openai_codex.client as client_mod

    monkeypatch.setattr(openai_codex, "AsyncCodex", FakeAsyncCodex)
    monkeypatch.setattr(openai_codex, "AsyncThread", FakeAsyncThread)
    monkeypatch.setattr(async_client_mod, "AsyncCodexClient", FakeAsyncClient)
    monkeypatch.setattr(client_mod, "CodexClient", FakeSyncClient)

    def handler(method: str, params: dict[str, object] | None) -> dict[str, object]:
        del method, params
        return {"decision": "accept"}

    broker = adapter_mod._build_broker_async_codex(handler)

    assert broker._client._sync.config.config_overrides == (  # type: ignore[attr-defined]
        "features.default_mode_request_user_input=true",
    )
    with_mcp = adapter_mod._build_broker_async_codex(
        handler,
        config_overrides=('mcp_servers.memory.url="http://host.docker.internal:8001/mcp"',),
    )
    assert with_mcp._client._sync.config.config_overrides == (  # type: ignore[attr-defined]
        "features.default_mode_request_user_input=true",
        'mcp_servers.memory.url="http://host.docker.internal:8001/mcp"',
    )

    async def _ensure() -> None:
        return None

    broker._ensure_initialized = _ensure  # type: ignore[method-assign]
    broker._client = FakeAsyncClient()  # type: ignore[attr-defined]
    thread = await broker.thread_start(
        cwd="/tmp", model="gpt", sandbox=SimpleNamespace(value="workspace-write")
    )
    assert thread.id == "broker-thread"
    assert started
    resumed_thread = await broker.thread_resume("broker-thread", cwd="/tmp", sandbox=None)
    assert resumed_thread.id == "broker-thread"
    assert resumed and resumed[0][0] == "broker-thread"


async def test_approval_handler_file_deny_and_cancel_paths(
    broker: tuple[CodexAdapter, HarnessSession],
) -> None:
    adapter, session = broker

    async def _answer(decision: ApprovalDecision) -> None:
        async for item in adapter.events(session):
            if isinstance(item, HarnessInteractionRequest):
                await adapter.answer_interaction(
                    session,
                    InteractionAnswer(
                        interaction_id=item.payload.interaction_id,
                        decision=decision,
                    ),
                )
                return

    deny_task = asyncio.create_task(_answer(ApprovalDecision.DENY))
    deny_result = await asyncio.to_thread(
        adapter._approval_handler,
        "item/fileChange/requestApproval",
        {
            "threadId": session.native_session_id,
            "turnId": "turn-1",
            "itemId": "file-1",
            "files": [{"path": "a.py", "kind": "edit"}],
            "reason": "edit",
        },
    )
    await asyncio.wait_for(deny_task, timeout=2.0)
    assert deny_result == {"decision": "decline"}

    cancel_task = asyncio.create_task(_answer(ApprovalDecision.CANCEL))
    cancel_result = await asyncio.to_thread(
        adapter._approval_handler,
        "item/commandExecution/requestApproval",
        {
            "threadId": session.native_session_id,
            "turnId": "turn-2",
            "itemId": "cmd-2",
            "command": ["rm", "-rf", "/"],
            "cwd": "/tmp",
        },
    )
    await asyncio.wait_for(cancel_task, timeout=2.0)
    assert cancel_result == {"decision": "cancel"}

    # Must run off the event-loop thread — handler blocks waiting on a Future.
    with pytest.raises(DomainError):
        await asyncio.to_thread(
            adapter._approval_handler,
            "item/unknown/requestApproval",
            {},
        )


@pytest.mark.asyncio
async def test_coerce_notification_fallbacks_and_require_session() -> None:
    adapter = CodexAdapter(client_factory=FakeCodex)

    class _Dump:
        def model_dump(self) -> dict[str, object]:
            return {
                "method": "agentMessageDelta",
                "thread_id": "t",
                "turn_id": "u",
                "item_id": "i",
                "delta": "x",
            }

    coerced = adapter._coerce_notification(_Dump())
    assert coerced is not None
    assert coerced["method"] == "agentMessageDelta"

    class _Dictish:
        def __init__(self) -> None:
            self.method = "turnStarted"
            self.thread_id = "t"
            self.turn_id = "u"

    dictish = adapter._coerce_notification(_Dictish())
    assert dictish is not None
    assert dictish["method"] == "turnStarted"

    class _HookStarted:
        method = "hook/started"
        payload: None = None

    assert adapter._coerce_notification(_HookStarted()) is None

    with pytest.raises(DomainError) as bad_shape:
        adapter._coerce_notification(object())
    assert bad_shape.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT

    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CODEX,
        native_session_id="t1",
    )
    with pytest.raises(DomainError):
        adapter._require_session(session)
    adapter._session = session
    adapter._closed = True
    with pytest.raises(DomainError):
        adapter._require_session(session)
    adapter._closed = False
    other = session.model_copy(update={"conversation_id": uuid4()})
    with pytest.raises(DomainError):
        adapter._require_session(other)


@pytest.mark.asyncio
async def test_start_forwards_mcp_overrides_to_client_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tth_codex.harness import adapter as adapter_mod

    captured: list[tuple[str, ...]] = []

    def fake_build(
        handler: object, *, yolo: bool = False, config_overrides: tuple[str, ...] = ()
    ) -> object:
        del handler, yolo
        captured.append(config_overrides)
        raise ImportError("stop after capturing overrides")

    monkeypatch.setattr(adapter_mod, "_build_broker_async_codex", fake_build)
    adapter = adapter_mod.CodexAdapter()
    release = SimpleNamespace(
        capabilities=SimpleNamespace(supports_resume=True), platforms=["linux"]
    )
    monkeypatch.setattr(adapter, "_release", release)

    def _allow(*args: object, **kwargs: object) -> None:
        del args, kwargs

    monkeypatch.setattr(adapter_mod, "enforce_published_operation", _allow)
    config = HarnessConfiguration(
        kind=HarnessKind.CODEX,
        working_directory="/tmp",
        mcp_servers=(
            HarnessMcpServer(
                name="memory",
                url="http://host.docker.internal:8001/mcp/projects/7/memory",
                headers=(HarnessMcpHeader(name="Authorization", value="Bearer tok"),),
            ),
        ),
    )
    with pytest.raises(DomainError):
        await adapter.start(
            StartSessionRequest(
                conversation_id=uuid4(),
                binding_id=uuid4(),
                configuration=config,
                launch=LaunchSnapshot(
                    harness_version="0.1",
                    working_directory="/tmp",
                    adapter_version="test",
                    capabilities=HarnessCapabilities(kind=HarnessKind.CODEX, version="0.1"),
                ),
            )
        )
    assert captured == [
        (
            'mcp_servers.memory.url="http://host.docker.internal:8001/mcp/projects/7/memory"',
            'mcp_servers.memory.http_headers={ "Authorization" = "Bearer tok" }',
        )
    ]
