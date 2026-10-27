"""Prime Agent RPC adapter behavior."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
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
from tth_types.enums import HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    InteractionAnswer,
    LaunchSnapshot,
    StructuredQuestionPayload,
)

from tth_prime_agent.harness.adapter import PrimeAgentAdapter


@pytest.mark.asyncio
async def test_prime_extension_question_preserves_multi_select() -> None:
    writes: list[dict[str, Any]] = []

    class Writer:
        async def write_stdin(self, data: bytes) -> None:
            writes.append(json.loads(data))

    adapter = PrimeAgentAdapter()
    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.PRIME_AGENT,
        native_session_id="prime-session",
    )
    adapter._session = session
    adapter._process = Writer()  # type: ignore[assignment]
    adapter._normalizer.begin_turn(uuid4())
    await adapter._handle_extension_ui(
        {
            "type": "extension_ui_request",
            "id": "ui-question",
            "method": "select",
            "title": "Choose a style",
            "options": [
                json.dumps(
                    {
                        "type": "talktoharnesses/structured-question",
                        "question": {
                            "id": "style",
                            "question": "Choose styles",
                            "options": [
                                {"label": "Done", "value": "Done"},
                                {
                                    "label": "Detailed",
                                    "value": "detailed",
                                    "description": "More context",
                                },
                            ],
                            "multiSelect": True,
                        },
                    }
                ),
            ],
        }
    )
    interaction = adapter._event_q.get_nowait()
    assert isinstance(interaction, HarnessInteractionRequest)
    assert isinstance(interaction.payload.request, StructuredQuestionPayload)
    question = interaction.payload.request.questions[0]
    assert question.id == "style"
    assert question.multi_select is True
    assert question.options[0].value == "Done"
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=interaction.payload.interaction_id,
            answers={"style": ["Done", "detailed"]},
        ),
    )
    assert writes == [
        {
            "type": "extension_ui_response",
            "id": "ui-question",
            "value": ('{"type":"talktoharnesses/structured-answer","values":["Done","detailed"]}'),
        }
    ]


class _FakePrimeProcess:
    def __init__(
        self, session_file: str | None = None, *, state_model: dict[str, str] | None = None
    ) -> None:
        self._stdout: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.state_model = state_model
        self.session_file = session_file or f"/tmp/{uuid4()}.jsonl"
        self.session_id = self.session_file.rsplit("/", 1)[-1].removesuffix(".jsonl")
        self.commands: list[dict[str, Any]] = []
        self.closed = False
        # provider/model ids set_model refuses, as for a model the provider retired.
        self.refused_models: set[str] = set()

    async def write_stdin(self, data: bytes) -> None:
        command = json.loads(data)
        self.commands.append(command)
        command_type = command["type"]
        if (
            command_type == "set_model"
            and f"{command['provider']}/{command['modelId']}" in self.refused_models
        ):
            await self._emit(
                {
                    "id": command["id"],
                    "type": "response",
                    "command": command_type,
                    "success": False,
                    "error": "unknown model",
                }
            )
            return
        if command_type == "switch_session":
            self.session_file = command["sessionPath"]
            self.session_id = self.session_file.rsplit("/", 1)[-1].removesuffix(".jsonl")
        if command_type == "set_model":
            # The session keeps a set model, as its session file does.
            self.state_model = {"provider": command["provider"], "id": command["modelId"]}
        response: dict[str, Any] = {
            "id": command["id"],
            "type": "response",
            "command": command_type,
            "success": True,
        }
        if command_type == "get_state":
            response["data"] = {
                "sessionFile": self.session_file,
                "sessionId": self.session_id,
                **({"model": self.state_model} if self.state_model else {}),
            }
        await self._emit(response)
        if command_type == "prompt":
            await self._emit(
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "done"},
                }
            )
            await self._emit(
                {
                    "type": "message_end",
                    "message": {
                        "id": "assistant-1",
                        "role": "assistant",
                        "usage": {
                            "input": 10,
                            "output": 2,
                            "cacheRead": 4,
                            "cacheWrite": 1,
                            "totalTokens": 12,
                        },
                    },
                }
            )
            await self._emit({"type": "agent_end", "messages": []})

    def stdout(self) -> AsyncIterator[bytes]:
        async def _stream() -> AsyncIterator[bytes]:
            while True:
                item = await self._stdout.get()
                if item is None:
                    return
                yield item

        return _stream()

    async def close_stdin(self) -> None:
        self.closed = True
        await self._stdout.put(None)

    async def _emit(self, value: dict[str, Any]) -> None:
        await self._stdout.put((json.dumps(value) + "\n").encode())


def _config() -> HarnessConfiguration:
    return HarnessConfiguration(
        kind=HarnessKind.PRIME_AGENT,
        working_directory="/tmp",
        model="anthropic/claude-sonnet-4-5",
        effort="high",
    )


def _launch() -> LaunchSnapshot:
    capabilities = HarnessCapabilities(
        kind=HarnessKind.PRIME_AGENT,
        version="0.7.1",
        supports_resume=True,
        supports_steer=True,
    )
    return LaunchSnapshot(
        resolved_executable="/bin/true",
        harness_version="0.7.1",
        working_directory="/tmp",
        adapter_version="2026.8.1",
        capabilities=capabilities,
    )


def test_build_argv_uses_effort_and_rejects_legacy_mode() -> None:
    adapter = PrimeAgentAdapter()
    argv = adapter.build_argv(_config())
    assert argv[-2:] == ("--thinking", "high")
    extension_path = Path(argv[argv.index("--extension") + 1])
    assert extension_path.name == "request_user_input.ts"
    assert extension_path.is_file()
    with pytest.raises(DomainError, match="mode no longer represents thinking"):
        adapter.build_argv(_config().model_copy(update={"mode": "high", "effort": None}))


async def _probe(config: HarnessConfiguration):
    del config
    from tth_prime_agent.harness.compatibility import match_release

    release = match_release("0.7.1", platform="linux")
    return release.to_harness_capabilities(), release


@pytest.mark.asyncio
async def test_start_submit_steer_and_close(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "tth_prime_agent.harness.adapter.probe_prime_agent",
        _probe,
    )
    process = _FakePrimeProcess()
    adapter = PrimeAgentAdapter()
    adapter.bind_process(process)  # type: ignore[arg-type]
    await adapter.probe(_config())
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=_config(),
            launch=_launch(),
        )
    )
    assert session.native_session_id == process.session_file
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="finish"))
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="more")) is False

    event_types: list[str] = []
    async for event in adapter.events(session):
        event_type = getattr(event, "type", None)
        assert isinstance(event_type, str)
        event_types.append(event_type)
        if event_type == "turn_completed":
            break
    assert event_types == [
        "assistant_message_started",
        "assistant_message_delta",
        "assistant_message_completed",
        "usage_updated",
        "turn_completed",
    ]
    await adapter.close(session)
    assert process.closed


@pytest.mark.asyncio
async def test_resume_switches_to_persisted_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "tth_prime_agent.harness.adapter.probe_prime_agent",
        _probe,
    )
    original = "/tmp/existing-prime-session.jsonl"
    process = _FakePrimeProcess()
    adapter = PrimeAgentAdapter()
    adapter.bind_process(process)  # type: ignore[arg-type]
    await adapter.probe(_config())
    session = await adapter.resume(
        ResumeSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=_config(),
            native_session_id=original,
            launch=_launch(),
        )
    )
    assert session.native_session_id == original
    assert process.commands[0]["type"] == "switch_session"
    assert process.commands[0]["sessionPath"] == original
    await adapter.close(session)


@pytest.mark.asyncio
async def test_yolo_is_accepted_on_create_and_resume_without_argv_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tth_prime_agent.harness.adapter.probe_prime_agent",
        _probe,
    )
    yolo = HarnessConfiguration(
        kind=HarnessKind.PRIME_AGENT,
        working_directory="/tmp",
        model="anthropic/claude-sonnet-4-5",
        effort="high",
        yolo=True,
    )
    process = _FakePrimeProcess()
    adapter = PrimeAgentAdapter()
    adapter.bind_process(process)  # type: ignore[arg-type]
    await adapter.probe(yolo)
    assert adapter.build_argv(yolo) == adapter.build_argv(_config())
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=yolo,
            launch=_launch(),
        )
    )
    await adapter.close(session)

    resume_process = _FakePrimeProcess()
    resume_adapter = PrimeAgentAdapter()
    resume_adapter.bind_process(resume_process)  # type: ignore[arg-type]
    await resume_adapter.probe(yolo)
    resumed = await resume_adapter.resume(
        ResumeSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=yolo,
            native_session_id="/tmp/existing-prime-session.jsonl",
            launch=_launch(),
        )
    )
    assert resume_process.commands[0]["type"] == "switch_session"
    await resume_adapter.close(resumed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "state_model", "baseline"),
    [
        ("anthropic/claude-sonnet-4-5", None, ("anthropic", "claude-sonnet-4-5")),
        # Without a configured model the session's own model is restored; a
        # model id may itself contain a slash.
        (
            None,
            {"provider": "prime-inference", "id": "z-ai/glm-5.2"},
            ("prime-inference", "z-ai/glm-5.2"),
        ),
    ],
)
async def test_turn_model_override_is_restored(
    monkeypatch: pytest.MonkeyPatch,
    configured: str | None,
    state_model: dict[str, str] | None,
    baseline: tuple[str, str],
) -> None:
    monkeypatch.setattr(
        "tth_prime_agent.harness.adapter.probe_prime_agent",
        _probe,
    )
    process = _FakePrimeProcess(state_model=state_model)
    adapter = PrimeAgentAdapter()
    adapter.bind_process(process)  # type: ignore[arg-type]
    configuration = _config().model_copy(update={"model": configured})
    await adapter.probe(configuration)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=configuration,
            launch=_launch(),
        )
    )

    async def submit_and_drain(model: str | None) -> None:
        await adapter.submit(
            session,
            TurnRequest(turn_id=uuid4(), prompt="finish", model=model),
        )
        async for event in adapter.events(session):
            if not isinstance(event, HarnessInteractionRequest) and event.type == "turn_completed":
                return

    await submit_and_drain("openai/gpt-5.2")
    await submit_and_drain(None)

    model_commands = [item for item in process.commands if item["type"] == "set_model"]
    assert [(item["provider"], item["modelId"]) for item in model_commands] == [
        ("openai", "gpt-5.2"),
        baseline,
    ]
    await adapter.close(session)


async def _session(
    monkeypatch: pytest.MonkeyPatch,
    process: _FakePrimeProcess,
    configured: str | None,
    *,
    resume: bool = False,
    session_model: str | None = None,
) -> tuple[PrimeAgentAdapter, HarnessSession]:
    monkeypatch.setattr("tth_prime_agent.harness.adapter.probe_prime_agent", _probe)
    adapter = PrimeAgentAdapter()
    adapter.bind_process(process)  # type: ignore[arg-type]
    configuration = _config().model_copy(update={"model": configured})
    await adapter.probe(configuration)
    ids = {"conversation_id": uuid4(), "binding_id": uuid4(), "launch": _launch()}
    if resume:
        session = await adapter.resume(
            ResumeSessionRequest(
                configuration=configuration,
                native_session_id=process.session_file,
                session_model=session_model,
                **ids,
            )
        )
    else:
        session = await adapter.start(StartSessionRequest(configuration=configuration, **ids))
    return adapter, session


async def _turn(adapter: PrimeAgentAdapter, session: HarnessSession, model: str | None) -> None:
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="finish", model=model))
    async for event in adapter.events(session):
        if not isinstance(event, HarnessInteractionRequest) and event.type == "turn_completed":
            return


def _set_models(process: _FakePrimeProcess) -> list[tuple[str, str]]:
    return [(c["provider"], c["modelId"]) for c in process.commands if c["type"] == "set_model"]


@pytest.mark.asyncio
async def test_resume_runs_on_the_model_the_configured_one_resolved_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prime Agent resolves a bare --model to provider/model in its session state.
    process = _FakePrimeProcess(state_model={"provider": "anthropic", "id": "claude-sonnet-4-5"})
    adapter, session = await _session(monkeypatch, process, "claude-sonnet-4-5", resume=True)
    await _turn(adapter, session, None)
    await _turn(adapter, session, "openai/gpt-5.2")
    await _turn(adapter, session, None)
    assert _set_models(process) == [("openai", "gpt-5.2"), ("anthropic", "claude-sonnet-4-5")]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_resume_switches_back_from_a_leftover_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The session file restores the override the previous runtime ended on.
    process = _FakePrimeProcess(state_model={"provider": "openai", "id": "gpt-5.2"})
    adapter, session = await _session(
        monkeypatch, process, None, resume=True, session_model="prime-inference/glm"
    )
    assert session.session_model == "prime-inference/glm"
    assert _set_models(process) == [("prime-inference", "glm")]
    await _turn(adapter, session, None)
    assert _set_models(process) == [("prime-inference", "glm")]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_resume_keeps_the_reported_model_when_prime_agent_refuses_the_recorded_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A recorded model the provider retired would fail every turn that names none.
    process = _FakePrimeProcess(state_model={"provider": "openai", "id": "gpt-5.2"})
    process.refused_models.add("prime-inference/retired")
    adapter, session = await _session(
        monkeypatch, process, None, resume=True, session_model="prime-inference/retired"
    )
    assert session.session_model == "openai/gpt-5.2"
    await _turn(adapter, session, None)
    assert _set_models(process) == [("prime-inference", "retired")]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_an_override_with_no_known_model_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prime Agent reports an unknown model before one is set.
    process = _FakePrimeProcess(state_model={"provider": "unknown", "id": "unknown"})
    adapter, session = await _session(monkeypatch, process, None)
    with pytest.raises(DomainError, match="could not be undone"):
        await adapter.submit(
            session, TurnRequest(turn_id=uuid4(), prompt="finish", model="openai/gpt-5.2")
        )
    assert _set_models(process) == []
    await adapter.close(session)


@pytest.mark.asyncio
async def test_an_override_is_refused_when_the_configured_model_cannot_be_switched_back_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # set_model takes provider/model, so a bare configured model is no baseline.
    process = _FakePrimeProcess()
    adapter, session = await _session(monkeypatch, process, "claude-sonnet-4-5")
    with pytest.raises(DomainError, match="could not be undone"):
        await adapter.submit(
            session, TurnRequest(turn_id=uuid4(), prompt="finish", model="openai/gpt-5.2")
        )
    assert _set_models(process) == []
    await adapter.close(session)


@pytest.mark.asyncio
async def test_an_override_takes_the_model_the_session_settled_on_since_it_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _FakePrimeProcess(state_model={"provider": "unknown", "id": "unknown"})
    adapter, session = await _session(monkeypatch, process, None)
    await _turn(adapter, session, None)
    # The first turn ran on Prime Agent's default model.
    process.state_model = {"provider": "prime-inference", "id": "glm"}
    await _turn(adapter, session, "openai/gpt-5.2")
    await _turn(adapter, session, None)
    assert _set_models(process) == [("openai", "gpt-5.2"), ("prime-inference", "glm")]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_close_switches_back_to_a_model_the_session_settled_on_since_it_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The proxy recorded no model when the session opened, so a resume could
    # not tell the settled baseline from the override left in place.
    process = _FakePrimeProcess(state_model={"provider": "unknown", "id": "unknown"})
    adapter, session = await _session(monkeypatch, process, None)
    assert session.session_model is None
    process.state_model = {"provider": "prime-inference", "id": "glm"}
    await _turn(adapter, session, "openai/gpt-5.2")
    await adapter.close(session)
    assert _set_models(process) == [("openai", "gpt-5.2"), ("prime-inference", "glm")]


@pytest.mark.asyncio
async def test_close_leaves_an_override_a_resume_switches_back_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _FakePrimeProcess(state_model={"provider": "prime-inference", "id": "glm"})
    adapter, session = await _session(monkeypatch, process, None)
    assert session.session_model == "prime-inference/glm"
    await _turn(adapter, session, "openai/gpt-5.2")
    await adapter.close(session)
    assert _set_models(process) == [("openai", "gpt-5.2")]


@pytest.mark.asyncio
async def test_close_does_not_switch_back_a_terminated_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _FakePrimeProcess(state_model={"provider": "unknown", "id": "unknown"})
    adapter, session = await _session(monkeypatch, process, None)
    process.state_model = {"provider": "prime-inference", "id": "glm"}
    await _turn(adapter, session, "openai/gpt-5.2")
    process.returncode = -9  # type: ignore[attr-defined]
    await adapter.close(session)
    assert _set_models(process) == [("openai", "gpt-5.2")]
