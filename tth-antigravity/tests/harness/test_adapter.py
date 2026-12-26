"""Antigravity adapter lifecycle, configuration, approvals, questions and auth."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from tth_types.adapter import (
    HarnessInteractionRequest,
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
    TurnRequest,
)
from tth_types.enums import ApprovalDecision, ErrorCode, HarnessKind, InteractionKind
from tth_types.errors import DomainError
from tth_types.events import (
    AssistantMessageCompletedPayload,
    HarnessEvent,
    ToolCompletedPayload,
    ToolRequestedPayload,
    TurnCompletedPayload,
    TurnInterruptedPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import (
    ApprovalRequestPayload,
    CommandApprovalAction,
    HarnessCapabilities,
    HarnessConfiguration,
    InteractionAnswer,
    LaunchSnapshot,
    StructuredQuestionPayload,
)

from tests.fakes import (
    AGY_VERSION,
    MODES,
    FakeAgyProcess,
    Finish,
    Hang,
    Notify,
    color_question,
    patch_probe,
    permission,
    run_command_call,
    text,
)
from tth_antigravity.acp.jsonrpc import JsonRpcRequest
from tth_antigravity.harness.adapter import AntigravityAdapter
from tth_antigravity.harness.argv import build_antigravity_argv

_Item = HarnessEvent | HarnessInteractionRequest


def _config(
    *,
    model: str | None = "gemini-3.8-flash",
    effort: str | None = None,
    mode: str | None = None,
    yolo: bool = False,
) -> HarnessConfiguration:
    return HarnessConfiguration(
        kind=HarnessKind.ANTIGRAVITY,
        working_directory="/tmp",
        model=model,
        effort=effort,
        mode=mode,
        yolo=yolo,
    )


def _launch() -> LaunchSnapshot:
    return LaunchSnapshot(
        resolved_executable="/usr/local/bin/agy",
        harness_version=AGY_VERSION,
        working_directory="/tmp",
        adapter_version="test",
        capabilities=HarnessCapabilities(kind=HarnessKind.ANTIGRAVITY, version=AGY_VERSION),
    )


async def _adapter(monkeypatch: pytest.MonkeyPatch, proc: FakeAgyProcess) -> AntigravityAdapter:
    patch_probe(monkeypatch)
    adapter = AntigravityAdapter()
    await adapter.probe(_config())
    adapter.bind_process(proc)  # type: ignore[arg-type]
    return adapter


async def _start(
    adapter: AntigravityAdapter, config: HarnessConfiguration | None = None
) -> HarnessSession:
    return await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config or _config(),
            launch=_launch(),
        )
    )


async def _next(stream: AsyncIterator[_Item]) -> _Item:
    return await asyncio.wait_for(anext(stream), timeout=2.0)


async def _until(stream: AsyncIterator[_Item], kind: type[Any]) -> list[_Item]:
    seen: list[_Item] = []
    while True:
        item = await _next(stream)
        seen.append(item)
        if isinstance(item, kind):
            return seen


@pytest.mark.parametrize("stage", ["session/set_config_option", "session/prompt"])
@pytest.mark.parametrize("fail", [False, True])
async def test_concurrent_submits_share_reserved_admission(
    monkeypatch: pytest.MonkeyPatch, stage: str, fail: bool
) -> None:
    proc = FakeAgyProcess(script={"wait": [Hang()]})
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    connection = adapter._connection
    assert connection is not None
    native_request = connection.request
    entered, release = asyncio.Event(), asyncio.Event()

    async def request(method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        if method == stage:
            entered.set()
            await release.wait()
            if fail:
                raise RuntimeError("admission failed")
        return await native_request(method, params, **kwargs)

    monkeypatch.setattr(connection, "request", request)
    turn = TurnRequest(turn_id=uuid4(), prompt="wait", model="gemini-4-argon")
    first = asyncio.create_task(adapter.submit(session, turn))
    await asyncio.wait_for(entered.wait(), 1)
    duplicate = asyncio.create_task(adapter.submit(session, turn))
    await asyncio.sleep(0)
    with pytest.raises(DomainError) as refused:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="another"))
    assert refused.value.code is ErrorCode.CONVERSATION_BUSY
    release.set()
    results = await asyncio.gather(first, duplicate, return_exceptions=True)
    if fail:
        assert isinstance(results[0], RuntimeError)
        assert results[0] is results[1]
        assert adapter._turn is None
        monkeypatch.setattr(connection, "request", native_request)
        if stage == "session/set_config_option":
            with pytest.raises(DomainError, match="connection is unavailable"):
                await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="wait"))
        else:
            await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="wait"))
    else:
        assert results == [None, None]
    expected = 0 if fail and stage == "session/set_config_option" else 1
    assert proc.methods().count("session/prompt") == expected
    await adapter.close(session)
    await proc.close()


async def test_valid_configuration_notification_updates_active_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeAgyProcess(
        script={
            "configuration": [
                Notify(
                    {
                        "sessionUpdate": "config_option_update",
                        "configOptions": [
                            {
                                "id": "model",
                                "category": "model",
                                "type": "select",
                                "currentValue": "new-model",
                                "options": [{"name": "New model", "value": "new-model"}],
                            }
                        ],
                    }
                ),
                Finish(),
            ]
        }
    )
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="configuration"))
    await _until(adapter.events(session), TurnCompletedPayload)
    assert adapter._config_options[0].currentValue == "new-model"
    await adapter.close(session)
    await proc.close()


@pytest.mark.parametrize("answer_first", [False, True])
@pytest.mark.parametrize("kind", ["approval", "elicitation"])
async def test_answer_and_interrupt_claim_each_native_interaction_once(
    monkeypatch: pytest.MonkeyPatch, answer_first: bool, kind: str
) -> None:
    proc = FakeAgyProcess(script={"wait": [Hang()]})
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="wait"))
    call = run_command_call("call-1", "ls")
    adapter._normalizer.on_session_update({"sessionId": proc.session_id, "update": call})
    native = (
        permission(proc.session_id, call) if kind == "approval" else color_question(proc.session_id)
    )
    handler = (
        adapter._on_permission_request if kind == "approval" else adapter._on_elicitation_request
    )
    await handler(JsonRpcRequest(id="first", method=native.method, params=native.params))
    interaction_id = next(iter(adapter._pending_interactions))
    # A second request must be settled even if sending the first response fails.
    await handler(JsonRpcRequest(id="second", method=native.method, params=native.params))
    connection = adapter._connection
    assert connection is not None
    entered, release = asyncio.Event(), asyncio.Event()
    responses: list[str | int] = []

    async def respond(rpc_id: str | int, _result: Any) -> None:
        responses.append(rpc_id)
        if rpc_id == "first":
            entered.set()
            await release.wait()
            raise RuntimeError("transport failed")

    monkeypatch.setattr(connection, "respond", respond)
    answer = InteractionAnswer(
        interaction_id=interaction_id,
        decision=ApprovalDecision.ALLOW_SESSION if kind == "approval" else None,
        answers={"q1": "1", "q2": ["1"]} if kind == "elicitation" else None,
    )
    winner = asyncio.create_task(
        adapter.answer_interaction(session, answer) if answer_first else adapter.interrupt(session)
    )
    await asyncio.wait_for(entered.wait(), 1)
    if answer_first:
        await adapter.interrupt(session)
    else:
        with pytest.raises(DomainError):
            await adapter.answer_interaction(session, answer)
    release.set()
    results = await asyncio.gather(winner, return_exceptions=True)
    assert isinstance(results[0], RuntimeError) if answer_first else results == [None]
    assert sorted(responses) == ["first", "second"]
    assert adapter._pending_interactions == {}
    assert adapter._normalizer._asked_tool_calls == {}
    if kind == "approval":
        assert bool(adapter._grants._granted) is answer_first
        assert not adapter._grants._asked
    await adapter.close(session)
    await proc.close()


async def _interaction(stream: AsyncIterator[_Item]) -> HarnessInteractionRequest:
    while True:
        item = await _next(stream)
        if isinstance(item, HarnessInteractionRequest):
            return item


async def _response(proc: FakeAgyProcess, rpc_id: str) -> dict[str, Any]:
    for _ in range(200):
        for response in proc.responses:
            if str(response.get("id")) == rpc_id:
                return response
        await asyncio.sleep(0.01)
    raise AssertionError(f"no response to {rpc_id}")


def test_argv_runs_the_acp_server_without_telemetry_and_maps_yolo() -> None:
    assert build_antigravity_argv() == ("acp", "--disable-telemetry")
    assert build_antigravity_argv(yolo=True) == (
        "acp",
        "--disable-telemetry",
        "--dangerously-skip-permissions",
    )
    assert AntigravityAdapter().build_argv(_config(yolo=True))[-1] == (
        "--dangerously-skip-permissions"
    )


async def test_start_selects_model_and_thinking_level_and_reports_the_session_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeAgyProcess()
    adapter = await _adapter(monkeypatch, proc)

    session = await _start(adapter, _config(model="gemini-3.8-flash", effort="low"))

    assert session.native_session_id == proc.session_id
    assert session.session_model == "gemini-3.8-flash"
    assert proc.config_values() == [("model", "gemini-3.8-flash"), ("thought_level", "low")]
    initialize = next(r for r in proc.requests if r["method"] == "initialize")
    assert initialize["params"]["clientCapabilities"]["elicitation"] == {"form": {}}
    await adapter.close(session)


async def test_unadvertised_model_or_effort_fails_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = await _adapter(monkeypatch, FakeAgyProcess())
    with pytest.raises(DomainError) as exc:
        await _start(adapter, _config(model="gemini-0"))
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert (exc.value.details["setting"], exc.value.details["value"]) == ("model", "gemini-0")
    assert "gemini-3.8-flash" in exc.value.details["supported"]

    adapter = await _adapter(monkeypatch, FakeAgyProcess())
    with pytest.raises(DomainError) as exc:
        await _start(adapter, _config(effort="extreme"))
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert (exc.value.details["setting"], exc.value.details["value"]) == ("effort", "extreme")
    assert exc.value.details["model"] is not None


async def test_a_turn_streams_text_and_reports_the_prompt_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = {"inputTokens": 100, "outputTokens": 7, "cachedReadTokens": 20, "totalTokens": 127}
    proc = FakeAgyProcess(script={"hi": [text("hel"), text("lo"), Finish(usage=usage)]})
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    stream = adapter.events(session)

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    seen = await _until(stream, TurnCompletedPayload)

    message = next(item for item in seen if isinstance(item, AssistantMessageCompletedPayload))
    assert message.text == "hello"
    reported = next(item for item in seen if isinstance(item, UsageUpdatedPayload))
    assert (reported.input_tokens, reported.output_tokens, reported.total_tokens) == (120, 7, 127)
    assert reported.cached_input_tokens == 20
    await adapter.close(session)


async def test_a_command_permission_is_an_approval_with_a_command_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeAgyProcess()
    call = run_command_call("call_1", "echo hi")
    proc.script["run"] = [
        Notify({**call, "status": "in_progress"}),
        permission(proc.session_id, call),
        Notify(
            {
                **call,
                "sessionUpdate": "tool_call_update",
                "status": "completed",
                "rawOutput": {"output": "hi\n", "exit_code": 0},
                "content": [{"type": "content", "content": {"type": "text", "text": "hi\n"}}],
            }
        ),
        Finish(),
    ]
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    stream = adapter.events(session)

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="run"))
    request = await _interaction(stream)

    approval = request.payload.request
    assert isinstance(approval, ApprovalRequestPayload)
    assert approval.tool_name == "run_command"
    assert approval.action == CommandApprovalAction.from_shell_line("echo hi")
    assert approval.summary == "echo hi"
    assert set(approval.available_decisions) == {
        ApprovalDecision.ALLOW_ONCE,
        ApprovalDecision.ALLOW_SESSION,
        ApprovalDecision.DENY,
        ApprovalDecision.CANCEL,
    }
    assert request.provider_correlation["tool_call_id"] == "call_1"

    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=request.payload.interaction_id, decision=ApprovalDecision.ALLOW_ONCE
        ),
    )
    seen = await _until(stream, TurnCompletedPayload)
    response = await _response(proc, request.provider_correlation["json_rpc_request_id"])
    assert response["result"] == {"outcome": {"outcome": "selected", "optionId": "allow"}}
    completed = next(item for item in seen if isinstance(item, ToolCompletedPayload))
    assert completed.tool_name == "run_command"
    assert completed.output_tail == "hi\n"
    await adapter.close(session)


async def test_allow_session_covers_the_same_command_whatever_its_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeAgyProcess()
    first = run_command_call("call_1", "echo hi", summary="first")
    second = run_command_call("call_2", "echo hi", summary="second")
    other = run_command_call("call_3", "echo bye", summary="third")
    proc.script["run"] = [
        Notify(first),
        permission(proc.session_id, first),
        Notify(second),
        permission(proc.session_id, second),
        Notify(other),
        permission(proc.session_id, other),
        Finish(),
    ]
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    stream = adapter.events(session)

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="run"))
    request = await _interaction(stream)
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=request.payload.interaction_id,
            decision=ApprovalDecision.ALLOW_SESSION,
        ),
    )
    # The repeat is answered without asking; a different command still asks.
    asked = await _interaction(stream)
    approval = asked.payload.request
    assert isinstance(approval, ApprovalRequestPayload)
    assert approval.action == CommandApprovalAction.from_shell_line("echo bye")
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=asked.payload.interaction_id, decision=ApprovalDecision.DENY
        ),
    )
    await _until(stream, TurnCompletedPayload)
    answers = [response["result"] for response in proc.responses]
    assert answers == [
        {"outcome": {"outcome": "selected", "optionId": "allow"}},
        {"outcome": {"outcome": "selected", "optionId": "allow"}},
        {"outcome": {"outcome": "selected", "optionId": "deny"}},
    ]
    await adapter.close(session)


async def test_cancelling_an_approval_cancels_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeAgyProcess()
    call = run_command_call("call_1", "sleep 60")
    proc.script["run"] = [Notify(call), permission(proc.session_id, call), Finish()]
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    stream = adapter.events(session)

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="run"))
    request = await _interaction(stream)
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=request.payload.interaction_id, decision=ApprovalDecision.CANCEL
        ),
    )

    await _until(stream, TurnInterruptedPayload)
    assert [n["method"] for n in proc.notifications] == ["session/cancel"]
    assert proc.responses[-1]["result"] == {"outcome": {"outcome": "cancelled"}}
    await adapter.close(session)


async def test_an_elicitation_form_is_a_structured_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeAgyProcess()
    proc.script["ask"] = [color_question(proc.session_id), text("noted"), Finish()]
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    stream = adapter.events(session)

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="ask"))
    request = await _interaction(stream)

    assert request.payload.kind is InteractionKind.STRUCTURED_QUESTION
    questions = request.payload.request
    assert isinstance(questions, StructuredQuestionPayload)
    color, fruits = questions.questions
    assert (color.id, color.question, color.multi_select, color.allow_other) == (
        "q1",
        "Pick a color",
        False,
        True,
    )
    assert [(o.label, o.value) for o in color.options] == [
        ("(Recommended) Red", "1"),
        ("Blue", "2"),
    ]
    assert (fruits.id, fruits.multi_select, fruits.allow_other) == ("q2", True, False)
    assert request.provider_correlation["tool_call_id"] == "call_q"

    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=request.payload.interaction_id,
            answers={"q1": "something green", "q2": ["2", "3"]},
        ),
    )
    await _until(stream, TurnCompletedPayload)
    assert proc.responses[-1]["result"] == {
        "action": "accept",
        "content": {"q1_other": "something green", "q2": ["2", "3"]},
    }
    await adapter.close(session)


async def test_a_chosen_option_answers_with_its_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeAgyProcess()
    proc.script["ask"] = [color_question(proc.session_id), Finish()]
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    stream = adapter.events(session)

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="ask"))
    request = await _interaction(stream)
    with pytest.raises(DomainError):
        # A free-form answer for a question without an ``_other`` key.
        await adapter.answer_interaction(
            session,
            InteractionAnswer(
                interaction_id=request.payload.interaction_id,
                answers={"q1": "2", "q2": ["kiwi"]},
            ),
        )
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=request.payload.interaction_id, answers={"q1": "2", "q2": ["1"]}
        ),
    )
    await _until(stream, TurnCompletedPayload)
    assert proc.responses[-1]["result"] == {"action": "accept", "content": {"q1": "2", "q2": ["1"]}}
    await adapter.close(session)


async def test_interrupt_cancels_a_pending_question_as_an_elicitation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeAgyProcess()
    proc.script["ask"] = [color_question(proc.session_id), Finish()]
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    stream = adapter.events(session)

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="ask"))
    await _interaction(stream)
    await adapter.interrupt(session)

    await _until(stream, TurnInterruptedPayload)
    assert proc.responses[-1]["result"] == {"action": "cancel"}
    await adapter.close(session)


async def test_interrupt_cancels_a_running_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = FakeAgyProcess(script={"wait": [Hang()]})
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    stream = adapter.events(session)

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="wait"))
    await asyncio.sleep(0.05)
    await adapter.interrupt(session)

    interrupted = (await _until(stream, TurnInterruptedPayload))[-1]
    assert isinstance(interrupted, TurnInterruptedPayload)
    assert interrupted.reason == "cancelled"
    await adapter.close(session)


async def test_auth_required_authenticates_with_the_gemini_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "virtual-key")
    proc = FakeAgyProcess(requires_auth=True)
    adapter = await _adapter(monkeypatch, proc)

    session = await _start(adapter)

    assert session.native_session_id == proc.session_id
    authenticate = next(r for r in proc.requests if r["method"] == "authenticate")
    assert authenticate["params"] == {"methodId": "gemini-api-key"}
    await adapter.close(session)


async def test_auth_required_without_a_key_names_the_missing_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    adapter = await _adapter(monkeypatch, FakeAgyProcess(requires_auth=True))

    with pytest.raises(DomainError) as exc:
        await _start(adapter)

    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert exc.value.details["reason"] == "authentication_required"


async def test_a_turn_model_is_switched_back_before_the_next_turn_and_on_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeAgyProcess()
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter, _config(model="gemini-3.8-flash", effort="low"))
    stream = adapter.events(session)

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="a", model="gemini-4-argon"))
    await _until(stream, TurnCompletedPayload)
    assert proc.model == "gemini-4-argon"
    # The configured thinking level is kept across the switch.
    assert proc.thought_level == "low"

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="b"))
    await _until(stream, TurnCompletedPayload)
    assert proc.model == "gemini-3.8-flash"

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="c", model="gemini-4-argon"))
    await _until(stream, TurnCompletedPayload)
    await adapter.close(session)
    # Recorded as the session model already, so close leaves the override for
    # the resume's switch back; the proxy passes the recorded model back.
    assert session.session_model == "gemini-3.8-flash"
    assert proc.requests[-1]["method"] == "session/close"


async def test_resume_uses_session_resume_and_switches_back_to_the_recorded_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeAgyProcess(
        model="gemini-4-argon",
        resume_updates=[
            {"sessionUpdate": "available_commands_update", "availableCommands": []},
            {"sessionUpdate": "session_info_update", "title": "Prior title"},
        ],
    )
    proc.resume_updates.append(
        {"sessionUpdate": "config_option_update", "configOptions": proc._config_options()}
    )
    adapter = await _adapter(monkeypatch, proc)

    session = await adapter.resume(
        ResumeSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=_config(model="gemini-3.8-flash"),
            native_session_id=proc.session_id,
            launch=_launch(),
            session_model="gemini-3.8-flash",
        )
    )

    assert "session/resume" in proc.methods()
    assert "session/load" not in proc.methods()
    assert session.native_session_id == proc.session_id
    assert session.session_model == "gemini-3.8-flash"
    assert proc.model == "gemini-3.8-flash"
    stream = adapter.events(session)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="new"))
    seen = await _until(stream, TurnCompletedPayload)
    assert not any(isinstance(item, ToolRequestedPayload) for item in seen)
    await adapter.close(session)


async def test_resume_requires_session_resuming(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = FakeAgyProcess(resume_session=False)
    adapter = await _adapter(monkeypatch, proc)
    with pytest.raises(DomainError) as exc:
        await adapter.resume(
            ResumeSessionRequest(
                conversation_id=uuid4(),
                binding_id=uuid4(),
                configuration=_config(),
                native_session_id="gone",
                launch=_launch(),
            )
        )
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert "session/resume" not in proc.methods()
    assert "session/load" not in proc.methods()


async def test_a_second_turn_while_one_runs_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = FakeAgyProcess(script={"wait": [Hang()]})
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="wait"))
    # The same turn again is a duplicate; another is refused.
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="wait"))
    with pytest.raises(DomainError) as exc:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="other"))
    assert exc.value.code is ErrorCode.CONVERSATION_BUSY
    await adapter.interrupt(session)
    await adapter.close(session)


async def test_steer_is_not_published(monkeypatch: pytest.MonkeyPatch) -> None:
    from tth_types.adapter import SteerRequest

    adapter = await _adapter(monkeypatch, FakeAgyProcess())
    session = await _start(adapter)
    assert await adapter.steer(session, SteerRequest(turn_id=uuid4(), prompt="x")) is False
    await adapter.close(session)


def test_unknown_interaction_answer_is_refused() -> None:
    adapter = AntigravityAdapter()
    adapter._session = HarnessSession(  # pyright: ignore[reportPrivateUsage]
        conversation_id=uuid4(), binding_id=uuid4(), kind=HarnessKind.ANTIGRAVITY
    )

    async def answer() -> None:
        adapter._connection = object()  # type: ignore[assignment]
        await adapter.answer_interaction(
            adapter._session,  # type: ignore[arg-type]
            InteractionAnswer(interaction_id=UUID(int=1), decision=ApprovalDecision.ALLOW_ONCE),
        )

    with pytest.raises(DomainError) as exc:
        asyncio.run(answer())
    assert exc.value.code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize("stage", ["configuration", "applied", "delivery"])
async def test_interrupt_owns_reserved_admission_and_duplicate_waiters(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    import json

    entered, release = asyncio.Event(), asyncio.Event()

    wire_methods: list[str] = []

    class GatedProcess(FakeAgyProcess):
        gate = False

        async def write_stdin(self, data: bytes) -> None:
            method = json.loads(data).get("method")
            if method is not None:
                wire_methods.append(method)
            target = "session/set_config_option" if stage == "configuration" else "session/prompt"
            if self.gate and method == target:
                entered.set()
                await release.wait()
            await super().write_stdin(data)

        async def _reply(self, req_id: object, result: dict[str, Any]) -> None:
            if self.gate and stage == "applied" and "configOptions" in result:
                entered.set()
                await release.wait()
            await super()._reply(req_id, result)

    proc = GatedProcess(script={"wait": [Hang()]})
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    proc.gate = True
    turn = TurnRequest(turn_id=uuid4(), prompt="wait", model="gemini-4-argon")
    first = asyncio.create_task(adapter.submit(session, turn))
    await asyncio.wait_for(entered.wait(), 1)
    duplicate = asyncio.create_task(adapter.submit(session, turn))
    await asyncio.sleep(0)
    interrupt = asyncio.create_task(adapter.interrupt(session))
    await asyncio.sleep(0)
    assert not interrupt.done()
    release.set()
    await asyncio.wait_for(interrupt, 1)
    results = await asyncio.gather(first, duplicate, return_exceptions=True)
    if stage != "delivery":
        assert all(isinstance(result, asyncio.CancelledError) for result in results)
        assert proc.methods().count("session/prompt") == 0
    else:
        assert results == [None, None]
        methods = wire_methods
        assert methods.count("session/prompt") == 1
        assert methods.index("session/prompt") < methods.index("session/cancel")
    await _until(adapter.events(session), TurnInterruptedPayload)
    # The same event loop settles the watcher before admitting the next turn.
    await asyncio.sleep(0)
    assert adapter._turn is None
    proc.gate = False
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="wait"))
    assert proc.model == "gemini-3.8-flash"
    await adapter.interrupt(session)
    await adapter.close(session)
    await proc.close()


async def test_missing_configuration_response_retires_connection_for_all_waiters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tth_antigravity.harness import adapter as adapter_mod

    applied = asyncio.Event()

    class MissingResponse(FakeAgyProcess):
        drop = False

        async def _reply(self, req_id: object, result: dict[str, Any]) -> None:
            if self.drop and "configOptions" in result:
                applied.set()
                return
            await super()._reply(req_id, result)

    proc = MissingResponse()
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    monkeypatch.setattr(adapter_mod, "_CONFIGURATION_TIMEOUT", 0.05)
    proc.drop = True
    turn = TurnRequest(turn_id=uuid4(), prompt="cancelled", model="gemini-4-argon")
    first = asyncio.create_task(adapter.submit(session, turn))
    await asyncio.wait_for(applied.wait(), 1)
    duplicate = asyncio.create_task(adapter.submit(session, turn))
    await asyncio.sleep(0)
    await asyncio.wait_for(adapter.interrupt(session), 1)
    results = await asyncio.gather(first, duplicate, return_exceptions=True)
    assert isinstance(results[0], TimeoutError)
    assert results[0] is results[1]
    assert proc.model == "gemini-4-argon"
    assert "session/prompt" not in proc.methods()
    assert adapter._connection is None
    assert adapter._turn is None
    with pytest.raises(DomainError, match="connection is unavailable"):
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="later"))
    await adapter.close(session)
    await proc.close()


async def test_idle_interrupt_cannot_claim_the_next_submission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeAgyProcess(script={"wait": [Hang()]})
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    idle = asyncio.create_task(adapter.interrupt(session))
    submission = asyncio.create_task(
        adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="wait"))
    )
    await asyncio.wait_for(asyncio.gather(idle, submission), 1)
    assert proc.methods().count("session/prompt") == 1
    assert not proc.notifications
    assert adapter._turn is not None and not adapter._turn.cancelled
    await adapter.close(session)
    await proc.close()


async def test_close_and_interrupt_callers_keep_the_captured_cleanup_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    class HeldCancel(FakeAgyProcess):
        async def write_stdin(self, data: bytes) -> None:
            import json

            if json.loads(data).get("method") == "session/cancel":
                entered.set()
                await release.wait()
            await super().write_stdin(data)

    proc = HeldCancel(script={"wait": [Hang()]})
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="wait"))
    first = asyncio.create_task(adapter.interrupt(session))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(adapter.interrupt(session))
    closing = asyncio.create_task(adapter.close(session))
    await asyncio.sleep(0)
    second.cancel()
    closing.cancel()
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    results = await asyncio.wait_for(
        asyncio.gather(first, second, closing, return_exceptions=True), 1
    )
    assert results[0] is None
    assert all(isinstance(result, asyncio.CancelledError) for result in results[1:])
    await adapter.close(session)
    assert adapter._turn is None
    assert len([n for n in proc.notifications if n["method"] == "session/cancel"]) == 1
    await proc.close()


@pytest.mark.parametrize("before_bind", [False, True])
async def test_typed_configuration_checks_session_before_mutating_options(
    monkeypatch: pytest.MonkeyPatch, before_bind: bool
) -> None:
    from tth_antigravity.acp.jsonrpc import JsonRpcNotification
    from tth_antigravity.acp.protocol import antigravity_acp_protocol

    proc = FakeAgyProcess()
    adapter = await _adapter(monkeypatch, proc)
    if before_bind:
        # session/resume establishes this identity before binding.
        adapter._normalizer.set_session(proc.session_id)
    else:
        await _start(adapter)
    before = adapter._config_options
    parser = antigravity_acp_protocol().parse_session_update
    for session_id in ("foreign-session", proc.session_id):
        update = parser(
            JsonRpcNotification(
                method="session/update",
                params={
                    "sessionId": session_id,
                    "update": {"sessionUpdate": "config_option_update", "configOptions": []},
                },
            )
        )
        if session_id != proc.session_id:
            with pytest.raises(DomainError) as failure:
                await adapter._on_session_update(update)
            assert failure.value.code is ErrorCode.PROTOCOL_ERROR
            assert adapter._config_options == before
        else:
            await adapter._on_session_update(update)
            assert adapter._config_options == ()
    if adapter._session is not None:
        await adapter.close(adapter._session)
    await proc.close()


async def test_completed_turn_remains_owned_until_its_interrupt_cleanup_settles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    class HeldCancel(FakeAgyProcess):
        async def write_stdin(self, data: bytes) -> None:
            import json

            if json.loads(data).get("method") == "session/cancel":
                entered.set()
                await release.wait()
            await super().write_stdin(data)

    proc = HeldCancel(script={"wait": [Hang()]})
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="wait"))
    interrupt = asyncio.create_task(adapter.interrupt(session))
    await asyncio.wait_for(entered.wait(), 1)
    # The provider completes before the delayed cancellation write settles.
    proc._cancelled.set()
    await _until(adapter.events(session), TurnInterruptedPayload)
    with pytest.raises(DomainError) as failure:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="later"))
    assert failure.value.code is ErrorCode.CONVERSATION_BUSY
    release.set()
    await interrupt
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="wait"))
    await asyncio.sleep(0)
    assert adapter._turn is not None and not adapter._turn.cancelled
    await adapter.close(session)
    await proc.close()


async def test_foreign_configuration_frame_faults_connection_without_mutating_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeAgyProcess(script={"wait": [Hang()]})
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter)
    before = adapter._config_options
    connection = adapter._connection
    assert connection is not None
    pending, _ = await connection.request(
        "session/prompt",
        {"sessionId": proc.session_id, "prompt": [{"type": "text", "text": "wait"}]},
    )
    await proc._put(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "foreign-session",
                "update": {"sessionUpdate": "config_option_update", "configOptions": []},
            },
        }
    )
    with pytest.raises(DomainError) as failure:
        await asyncio.wait_for(pending, 1)
    assert failure.value.code is ErrorCode.PROTOCOL_ERROR
    assert failure.value.details == {"expected": proc.session_id, "got": "foreign-session"}
    assert adapter._config_options == before
    # Settle the fake provider's hanging prompt before closing its transport.
    proc._cancelled.set()
    await adapter.close(session)
    await proc.close()


async def test_start_and_resume_apply_advertised_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = FakeAgyProcess(modes=MODES)
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter, _config(model="gemini-3.8-flash", mode="accept-edits"))
    assert session.mode == "accept-edits"
    assert proc.mode == "accept-edits"
    assert ("mode", "accept-edits") in proc.config_values()
    await adapter.close(session)

    resumed_proc = FakeAgyProcess(modes=MODES)
    resumed_adapter = await _adapter(monkeypatch, resumed_proc)
    resumed = await resumed_adapter.resume(
        ResumeSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=_config(model="gemini-3.8-flash", mode="accept-edits"),
            native_session_id=resumed_proc.session_id,
            launch=_launch(),
            session_model="gemini-3.8-flash",
        )
    )
    assert resumed.mode == "accept-edits"
    assert resumed_proc.mode == "accept-edits"
    assert ("mode", "accept-edits") in resumed_proc.config_values()
    await resumed_adapter.close(resumed)


async def test_stale_config_option_update_does_not_skip_model_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A delayed config_option_update from an earlier model switch can overwrite
    # _config_options with the target model after the session has moved on;
    # per-turn switches must still send session/set_config_option.
    proc = FakeAgyProcess()
    stale = [
        {
            "id": "model",
            "name": "Model",
            "category": "model",
            "type": "select",
            "currentValue": "gemini-4-argon",
            "options": [
                {"value": "gemini-4-argon", "name": "Gemini 4 Argon"},
                {"value": "gemini-3.8-flash", "name": "Gemini 3.8 Flash"},
            ],
        },
        {
            "id": "thought_level",
            "name": "Thinking Level",
            "category": "thought_level",
            "type": "select",
            "currentValue": "low",
            "options": [
                {"value": "low", "name": "Low"},
                {"value": "medium", "name": "Medium"},
                {"value": "high", "name": "High"},
            ],
        },
    ]
    proc.script["first"] = [
        Notify({"sessionUpdate": "config_option_update", "configOptions": stale}),
        Finish(),
    ]
    adapter = await _adapter(monkeypatch, proc)
    session = await _start(adapter, _config(model="gemini-3.8-flash", effort="low"))
    stream = adapter.events(session)

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="first"))
    await _until(stream, TurnCompletedPayload)
    assert proc.model == "gemini-3.8-flash"
    assert adapter._current_model() == "gemini-4-argon"

    await adapter.submit(
        session, TurnRequest(turn_id=uuid4(), prompt="second", model="gemini-4-argon")
    )
    await _until(stream, TurnCompletedPayload)
    assert proc.model == "gemini-4-argon"
    assert proc.config_values()[-2:] == [("model", "gemini-4-argon"), ("thought_level", "low")]
    await adapter.close(session)
