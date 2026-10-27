"""Grok adapter live usage notification tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from tth_types.adapter import ResumeSessionRequest, StartSessionRequest, TurnRequest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.events import (
    CostUpdatedPayload,
    TurnCompletedPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import (
    HarnessConfiguration,
    HarnessMcpHeader,
    HarnessMcpServer,
    LaunchSnapshot,
)
from tth_types.sandbox import SandboxPolicyRef

from tests.fakes import _FakeAcpProcess
from tth_grok import command_guard
from tth_grok.harness.adapter import GrokAdapter, _require_command_guard
from tth_grok.harness.compatibility import match_release


class _UsageAcpProcess(_FakeAcpProcess):
    def __init__(self, *, stray_response: bool = False, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.stray_response = stray_response

    async def _respond(self, msg: dict[str, Any]) -> None:
        if msg.get("method") == "session/prompt":
            if self.stray_response:
                await self._stdout_q.put(
                    b'{"jsonrpc":"2.0","id":"unmatched","result":{"stopReason":"cancelled"}}\n'
                )
            params_obj = msg.get("params")
            params = cast(dict[str, object], params_obj) if isinstance(params_obj, dict) else {}
            notification = {
                "jsonrpc": "2.0",
                "method": "_x.ai/session_notification",
                "params": {
                    "sessionId": params.get("sessionId"),
                    "update": {
                        "sessionUpdate": "turn_completed",
                        "usage": {
                            "inputTokens": 10,
                            "outputTokens": 3,
                            "totalTokens": 13,
                            "cachedReadTokens": 2,
                            "costUsdTicks": 10_000_000_000,
                        },
                    },
                },
            }
            await self._stdout_q.put((json.dumps(notification) + "\n").encode())
        await super()._respond(msg)


@pytest.mark.asyncio
@pytest.mark.parametrize("stray_response", [False, True])
async def test_live_xai_usage_is_emitted_before_prompt_terminal(stray_response: bool) -> None:
    release = match_release("grok 1.0.5 (5115b46bc9) [stable]", platform="linux")
    adapter = GrokAdapter()
    adapter._release = release
    adapter._capabilities = release.to_harness_capabilities()
    process = _UsageAcpProcess(agent_version="1.0.5", stray_response=stray_response)
    adapter.bind_process(process)  # type: ignore[arg-type]
    configuration = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp")
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=configuration,
            launch=LaunchSnapshot(
                harness_version="1.0.5",
                working_directory="/tmp",
                adapter_version="test",
                capabilities=release.to_harness_capabilities(),
            ),
        )
    )
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hello"))

    stream = adapter.events(session)
    events = [await asyncio.wait_for(anext(stream), timeout=1) for _ in range(3)]

    assert [type(event) for event in events] == [
        UsageUpdatedPayload,
        CostUpdatedPayload,
        TurnCompletedPayload,
    ]
    usage = events[0]
    assert isinstance(usage, UsageUpdatedPayload)
    assert usage.turn_id == turn_id
    assert usage.input_tokens == 10
    assert usage.output_tokens == 3
    assert usage.total_tokens == 13
    assert usage.cached_input_tokens == 2
    cost = events[1]
    assert isinstance(cost, CostUpdatedPayload)
    assert cost.turn_id == turn_id
    assert cost.cost == "1"
    assert cost.currency == "USD"
    await adapter.close(session)


# ---------------------------------------------------------------------------
# Duplicate turn submission guard
# ---------------------------------------------------------------------------


class _RecordingPromptProcess(_FakeAcpProcess):
    """Records session/prompt calls; optionally leaves them unresolved so the
    prompt watcher stays live."""

    def __init__(self, *, resolve_prompts: bool, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.prompt_calls: list[dict[str, Any]] = []
        self._resolve_prompts = resolve_prompts

    async def write_stdin(self, data: bytes) -> None:
        line = data.decode("utf-8").strip()
        if line:
            msg = json.loads(line)
            if msg.get("method") == "session/prompt":
                self.prompt_calls.append(msg)
        await super().write_stdin(data)

    async def _respond(self, msg: dict[str, Any]) -> None:
        if msg.get("method") == "session/prompt" and not self._resolve_prompts:
            return
        await super()._respond(msg)


async def _started_adapter(
    proc: _FakeAcpProcess,
    *,
    resume: bool = False,
    session_model: str | None = None,
    model: str | None = None,
) -> tuple[GrokAdapter, Any]:
    release = match_release("grok 1.0.5 (5115b46bc9) [stable]", platform="linux")
    adapter = GrokAdapter()
    adapter._release = release
    adapter._capabilities = release.to_harness_capabilities()
    adapter.bind_process(proc)  # type: ignore[arg-type]
    request = StartSessionRequest(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        configuration=HarnessConfiguration(
            kind=HarnessKind.GROK, working_directory="/tmp", model=model
        ),
        launch=LaunchSnapshot(
            harness_version="1.0.5",
            working_directory="/tmp",
            adapter_version="test",
            capabilities=release.to_harness_capabilities(),
        ),
    )
    if resume:
        session = await adapter.resume(
            ResumeSessionRequest(
                **request.model_dump(),
                native_session_id="existing-session",
                session_model=session_model,
            )
        )
    else:
        session = await adapter.start(request)
    return adapter, session


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize(
    ("auth_methods", "api_key", "expected_method"),
    [
        (("grok.com", "cached_token"), False, "cached_token"),
        (("cached_token", "xai.api_key"), True, "xai.api_key"),
        (("cached_token", "xai.api_key"), False, "cached_token"),
        ((), False, None),
    ],
)
async def test_authentication_follows_auth_required_error(
    monkeypatch: pytest.MonkeyPatch,
    resume: bool,
    auth_methods: tuple[str, ...],
    api_key: bool,
    expected_method: str | None,
) -> None:
    """ACP signals auth need via the session error, so authenticate only then."""
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    if api_key:
        monkeypatch.setenv("XAI_API_KEY", "test-key")
    proc = _FakeAcpProcess(agent_version="1.0.5", auth_methods=auth_methods)
    adapter, session = await _started_adapter(proc, resume=resume)
    try:
        operation = "session/load" if resume else "session/new"
        methods = [request["method"] for request in proc.requests]
        assert methods == [
            "initialize",
            operation,
            *(["authenticate", operation] if expected_method else []),
        ]
        if expected_method:
            assert proc.requests[2]["params"] == {
                "methodId": expected_method,
                "_meta": {"headless": True},
            }
    finally:
        await adapter.close(session)


@pytest.mark.parametrize("resume", [False, True])
async def test_logged_in_agent_advertising_methods_is_not_forced_to_authenticate(
    resume: bool,
) -> None:
    proc = _FakeAcpProcess(agent_version="1.0.5", auth_methods=("cached_token",))
    proc._authenticated = True
    adapter, session = await _started_adapter(proc, resume=resume)
    try:
        methods = [request["method"] for request in proc.requests]
        assert methods == ["initialize", "session/load" if resume else "session/new"]
    finally:
        await adapter.close(session)


@pytest.mark.parametrize(
    ("auth_methods", "reject_auth", "reason", "message"),
    [
        (("grok.com",), False, "authentication_required", "Grok credentials are unavailable"),
        (("cached_token",), True, "authentication_failed", "Grok authentication failed"),
    ],
)
async def test_unusable_or_rejected_authentication_fails_start(
    monkeypatch: pytest.MonkeyPatch,
    auth_methods: tuple[str, ...],
    reject_auth: bool,
    reason: str,
    message: str,
) -> None:
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    proc = _FakeAcpProcess(
        agent_version="1.0.5", auth_methods=auth_methods, reject_auth=reject_auth
    )
    with pytest.raises(DomainError, match=message) as exc:
        await _started_adapter(proc)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert exc.value.details["reason"] == reason
    methods = [request["method"] for request in proc.requests]
    assert methods == ["initialize", "session/new", *(["authenticate"] if reject_auth else [])]


@pytest.mark.asyncio
async def test_duplicate_submit_same_turn_is_noop_while_prompt_active() -> None:
    proc = _RecordingPromptProcess(resolve_prompts=False, agent_version="1.0.5")
    adapter, session = await _started_adapter(proc)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="one"))
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="one again"))
    assert len(proc.prompt_calls) == 1
    await adapter.close(session)


@pytest.mark.asyncio
async def test_submit_different_turn_while_prompt_active_raises_busy() -> None:
    proc = _RecordingPromptProcess(resolve_prompts=False, agent_version="1.0.5")
    adapter, session = await _started_adapter(proc)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="one"))
    with pytest.raises(DomainError) as exc_info:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="two"))
    assert exc_info.value.code is ErrorCode.CONVERSATION_BUSY
    assert len(proc.prompt_calls) == 1
    await adapter.close(session)


@pytest.mark.asyncio
async def test_submit_allowed_after_prompt_resolves() -> None:
    proc = _RecordingPromptProcess(resolve_prompts=True, agent_version="1.0.5")
    adapter, session = await _started_adapter(proc)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="one"))
    # The fake resolves session/prompt immediately; let the watcher finish.
    await asyncio.sleep(0.05)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="two"))
    assert len(proc.prompt_calls) == 2
    await adapter.close(session)


@pytest.mark.parametrize("resume", [False, True])
async def test_turn_model_override_switches_and_restores_the_session_model(
    resume: bool,
) -> None:
    proc = _FakeAcpProcess(agent_version="1.0.5")
    adapter, session = await _started_adapter(proc, resume=resume)

    async def turn(model: str | None) -> None:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi", model=model))
        await asyncio.sleep(0.05)

    try:
        for model in ("grok-other", "grok-other", None, None):
            await turn(model)
        switches = [
            request["params"]["modelId"]
            for request in proc.requests
            if request["method"] == "session/set_model"
        ]
        assert switches == ["grok-other", "grok-default"]
        assert proc.grok_model == "grok-default"
    finally:
        await adapter.close(session)


async def test_start_reports_the_model_the_session_runs_on() -> None:
    proc = _FakeAcpProcess(agent_version="1.0.5")
    adapter, session = await _started_adapter(proc)
    assert session.session_model == "grok-default"
    await adapter.close(session)


def _grok_switches(proc: _FakeAcpProcess) -> list[str]:
    return [r["params"]["modelId"] for r in proc.requests if r["method"] == "session/set_model"]


async def test_resume_switches_back_from_a_leftover_override() -> None:
    # The previous runtime ended on an override, which Grok reports on load.
    proc = _FakeAcpProcess(agent_version="1.0.5")
    proc.grok_model = "grok-other"
    adapter, session = await _started_adapter(proc, resume=True, session_model="grok-default")
    assert session.session_model == "grok-default"
    assert _grok_switches(proc) == ["grok-default"]
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    await asyncio.sleep(0.05)
    assert _grok_switches(proc) == ["grok-default"]
    await adapter.close(session)


async def test_resume_keeps_the_reported_model_when_grok_refuses_the_recorded_one() -> None:
    # A recorded model Grok retired would fail every turn that names none.
    proc = _FakeAcpProcess(agent_version="1.0.5")
    proc.grok_model = "grok-other"
    adapter, session = await _started_adapter(proc, resume=True, session_model="grok-retired")
    assert session.session_model == "grok-other"
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    await asyncio.sleep(0.05)
    assert _grok_switches(proc) == ["grok-retired"]
    assert len([r for r in proc.requests if r["method"] == "session/prompt"]) == 1
    await adapter.close(session)


async def test_close_switches_back_to_a_configured_model_the_proxy_did_not_record() -> None:
    # Grok named no model, so the proxy recorded none for a resume to switch back to.
    proc = _FakeAcpProcess(agent_version="1.0.5")
    proc.report_model = False
    adapter, session = await _started_adapter(proc, model="grok-default")
    assert session.session_model is None
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi", model="grok-other"))
    await asyncio.sleep(0.05)
    await adapter.close(session)
    assert _grok_switches(proc) == ["grok-other", "grok-default"]


async def test_close_leaves_an_override_a_resume_switches_back_from() -> None:
    proc = _FakeAcpProcess(agent_version="1.0.5")
    adapter, session = await _started_adapter(proc)
    assert session.session_model == "grok-default"
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi", model="grok-other"))
    await asyncio.sleep(0.05)
    await adapter.close(session)
    assert _grok_switches(proc) == ["grok-other"]


async def test_rejected_turn_model_fails_the_submit() -> None:
    proc = _FakeAcpProcess(agent_version="1.0.5")
    adapter, session = await _started_adapter(proc)
    try:
        with pytest.raises(DomainError, match="grok rejected model") as exc:
            await adapter.submit(
                session, TurnRequest(turn_id=uuid4(), prompt="hi", model="grok-unknown")
            )
        assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
        assert not [r for r in proc.requests if r["method"] == "session/prompt"]
    finally:
        await adapter.close(session)


async def test_start_passes_configured_mcp_servers_over_acp() -> None:
    proc = _FakeAcpProcess(agent_version="1.0.5")
    release = match_release("grok 1.0.5 (5115b46bc9) [stable]", platform="linux")
    adapter = GrokAdapter()
    adapter._release = release
    adapter._capabilities = release.to_harness_capabilities()
    adapter.bind_process(proc)  # type: ignore[arg-type]
    config = HarnessConfiguration(
        kind=HarnessKind.GROK,
        working_directory="/tmp",
        mcp_servers=(
            HarnessMcpServer(
                name="memory",
                url="http://host.docker.internal:8001/mcp/projects/7/memory",
                headers=(HarnessMcpHeader(name="Authorization", value="Bearer tok"),),
            ),
        ),
    )
    assert adapter._capabilities.supports_mcp_servers is True

    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=LaunchSnapshot(
                harness_version="1.0.5",
                working_directory="/tmp",
                adapter_version="test",
                capabilities=release.to_harness_capabilities(),
            ),
        )
    )
    new = next(msg for msg in proc.requests if msg.get("method") == "session/new")
    assert new["params"]["mcpServers"] == [
        {
            "type": "http",
            "name": "memory",
            "url": "http://host.docker.internal:8001/mcp/projects/7/memory",
            "headers": [{"name": "Authorization", "value": "Bearer tok"}],
        }
    ]
    await adapter.close(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", (None, "", "default"))
async def test_probe_accepts_only_the_default_mode(
    monkeypatch: pytest.MonkeyPatch, mode: str | None
) -> None:
    release = match_release("grok 1.0.5 (5115b46bc9) [stable]", platform="linux")

    async def probe_grok(_config: HarnessConfiguration):
        return release.to_harness_capabilities(), release

    monkeypatch.setattr("tth_grok.harness.adapter.probe_grok", probe_grok)

    caps = await GrokAdapter().probe(
        HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp", mode=mode)
    )

    assert caps.modes == ()


@pytest.mark.asyncio
async def test_probe_rejects_a_mode_grok_cannot_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    async def probe_grok(_config: HarnessConfiguration):
        raise AssertionError("mode must be rejected before the CLI probe")

    monkeypatch.setattr("tth_grok.harness.adapter.probe_grok", probe_grok)

    with pytest.raises(DomainError) as exc:
        await GrokAdapter().probe(
            HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp", mode="plan")
        )

    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert exc.value.details == {"mode": "plan"}


@pytest.mark.asyncio
async def test_start_and_resume_reject_a_mode_grok_cannot_apply() -> None:
    proc = _FakeAcpProcess(agent_version="1.0.5")
    release = match_release("grok 1.0.5 (5115b46bc9) [stable]", platform="linux")
    adapter = GrokAdapter()
    adapter._release = release
    adapter._capabilities = release.to_harness_capabilities()
    adapter.bind_process(proc)  # type: ignore[arg-type]
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp", mode="plan")
    launch = LaunchSnapshot(
        harness_version="1.0.5",
        working_directory="/tmp",
        adapter_version="test",
        capabilities=release.to_harness_capabilities(),
    )

    with pytest.raises(DomainError) as start_exc:
        await adapter.start(
            StartSessionRequest(
                conversation_id=uuid4(),
                binding_id=uuid4(),
                configuration=config,
                launch=launch,
            )
        )
    with pytest.raises(DomainError) as resume_exc:
        await adapter.resume(
            ResumeSessionRequest(
                conversation_id=uuid4(),
                binding_id=uuid4(),
                native_session_id="acp-existing",
                configuration=config,
                launch=launch,
            )
        )

    for exc in (start_exc, resume_exc):
        assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
        assert exc.value.details == {"mode": "plan"}
    assert proc.requests == []


def _policy_config(*, policy: bool = True) -> HarnessConfiguration:
    return HarnessConfiguration(
        kind=HarnessKind.GROK,
        working_directory="/workspace",
        sandbox_policy=SandboxPolicyRef(id=uuid4(), revision=1) if policy else None,
    )


def test_policy_sessions_need_the_hook_the_coverage_promises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    managed = tmp_path / "managed_config.toml"
    monkeypatch.setattr(command_guard, "MANAGED_CONFIG", managed)
    monkeypatch.setenv("TTH_COMMAND_CHECK_URL", "http://gateway/__tth/command-check")
    # An image built before the hook has no managed config.
    with pytest.raises(DomainError) as missing:
        _require_command_guard(_policy_config())
    assert missing.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    managed.write_text(
        '[[hooks.PreToolUse]]\nmatcher = "Bash|run_terminal_command"\n'
        '[[hooks.PreToolUse.hooks]]\ntype = "command"\n'
        'command = "/opt/tth/venv/bin/python"\nargs = ["-I", "-m", "tth_grok.command_guard"]\n'
    )
    _require_command_guard(_policy_config())
    monkeypatch.delenv("TTH_COMMAND_CHECK_URL")
    with pytest.raises(DomainError) as no_url:
        _require_command_guard(_policy_config())
    assert no_url.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    # Without a policy there is nothing to guard.
    _require_command_guard(_policy_config(policy=False))


@pytest.mark.asyncio
async def test_probe_refuses_a_policy_on_an_image_without_the_hook(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(command_guard, "MANAGED_CONFIG", tmp_path / "missing.toml")
    monkeypatch.setenv("TTH_COMMAND_CHECK_URL", "http://gateway/__tth/command-check")
    with pytest.raises(DomainError) as refused:
        await GrokAdapter().probe(_policy_config())
    assert refused.value.code is ErrorCode.SANDBOX_UNAVAILABLE
