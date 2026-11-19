"""Unit coverage for broker-compatible AsyncCodex construction."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
from tth_types.adapter import StartSessionRequest
from tth_types.enums import ApprovalDecision

from tests.harness.fakes import FakeCodex, harness_config
from tests.releases import launch_snapshot
from tth_codex.harness import adapter as adapter_mod
from tth_codex.harness.adapter import CodexAdapter


def test_build_broker_async_codex_forwards_approval_handler_and_config_overrides() -> None:
    def handler(method: str, params: dict[str, object] | None) -> dict[str, str]:
        del method, params
        return {"decision": "decline"}

    client = adapter_mod._build_broker_async_codex(handler)
    with_mcp = adapter_mod._build_broker_async_codex(
        handler,
        config_overrides=('mcp_servers.memory.url="http://host.docker.internal:8001/mcp"',),
    )
    try:
        assert type(client).__name__ == "BrokerAsyncCodex"
        sync = client._client._sync
        assert sync._approval_handler is handler
        assert sync.config.config_overrides == ("features.default_mode_request_user_input=true",)
        assert with_mcp._client._sync.config.config_overrides == (
            "features.default_mode_request_user_input=true",
            'mcp_servers.memory.url="http://host.docker.internal:8001/mcp"',
        )
    finally:
        # Construction must not start the process; still close transport state.
        for built in (client, with_mcp):
            close = getattr(built._client._sync, "close", None)
            if callable(close):
                close()


@pytest.mark.asyncio
async def test_interrupt_and_close_cancel_pending(
    compatible_codex_probe: None,
) -> None:
    FakeCodex.instances.clear()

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
    loop = __import__("asyncio").get_running_loop()
    fut = loop.create_future()
    adapter._pending_interactions[uuid4()] = fut
    await adapter.interrupt(session)
    assert fut.result().decision is ApprovalDecision.CANCEL

    fut2 = loop.create_future()
    adapter._pending_interactions[uuid4()] = fut2
    await adapter.close(session)
    assert fut2.result().decision is ApprovalDecision.CANCEL


@pytest.mark.asyncio
async def test_thread_start_override_forces_user_reviewer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(method: str, params: dict[str, object] | None) -> dict[str, str]:
        del method, params
        return {"decision": "accept"}

    client = adapter_mod._build_broker_async_codex(handler)
    started: dict[str, object] = {}

    async def fake_ensure() -> None:
        return None

    async def fake_thread_start(params: object) -> SimpleNamespace:
        started["params"] = params
        thread = SimpleNamespace(id="thr-1", path="/codex/sessions/rollout-x-thr-1.jsonl")
        return SimpleNamespace(thread=thread, model="gpt-test")

    monkeypatch.setattr(client, "_ensure_initialized", fake_ensure)
    monkeypatch.setattr(client._client, "thread_start", fake_thread_start)

    thread = await client.thread_start(
        cwd="/tmp",
        model="m",
        service_tier="priority",
        sandbox=SimpleNamespace(value="workspace-write"),
    )
    assert thread.id == "thr-1"
    # Where Codex keeps the thread's rollout, for reading its model calls back.
    assert client.thread_paths == {"thr-1": "/codex/sessions/rollout-x-thr-1.jsonl"}
    params = cast(SimpleNamespace, started["params"])
    assert params.approvals_reviewer.value == "user"
    assert params.cwd == "/tmp"
    assert params.service_tier == "priority"


@pytest.mark.asyncio
async def test_thread_start_and_resume_yolo_uses_never_without_reviewer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = adapter_mod._build_broker_async_codex(None, yolo=True)
    started: dict[str, object] = {}
    resumed: dict[str, object] = {}

    async def fake_ensure() -> None:
        return None

    async def fake_thread_start(params: object) -> SimpleNamespace:
        started["params"] = params
        return SimpleNamespace(thread=SimpleNamespace(id="thr-yolo", path=None), model="gpt-test")

    async def fake_thread_resume(thread_id: str, params: object) -> SimpleNamespace:
        resumed["params"] = params
        return SimpleNamespace(thread=SimpleNamespace(id=thread_id, path=None), model="gpt-test")

    monkeypatch.setattr(client, "_ensure_initialized", fake_ensure)
    monkeypatch.setattr(client._client, "thread_start", fake_thread_start)
    monkeypatch.setattr(client._client, "thread_resume", fake_thread_resume)

    thread = await client.thread_start(
        cwd="/tmp",
        model="m",
        sandbox=SimpleNamespace(value="workspace-write"),
    )
    assert thread.id == "thr-yolo"
    start_params = cast(SimpleNamespace, started["params"])
    assert start_params.approval_policy.root.value == "never"
    assert getattr(start_params, "approvals_reviewer", None) is None
    assert start_params.sandbox.value == "workspace-write"

    resumed_thread = await client.thread_resume(
        "thr-yolo",
        cwd="/tmp",
        model="m",
        service_tier="priority",
        sandbox=SimpleNamespace(value="read-only"),
    )
    assert resumed_thread.id == "thr-yolo"
    assert client.thread_models["thr-yolo"] == "gpt-test"
    assert client.thread_paths == {}
    resume_params = cast(SimpleNamespace, resumed["params"])
    assert resume_params.service_tier == "priority"
    assert start_params.service_tier is None
    assert resume_params.approval_policy.root.value == "never"
    assert getattr(resume_params, "approvals_reviewer", None) is None
    assert resume_params.sandbox.value == "read-only"
