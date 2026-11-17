"""A session create reuses the probe the proxy made just before it.

Vendored identically into every split (see scripts/check_split_drift.py).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from django.test import AsyncClient
from tth_types.harness import HarnessCapabilities, HarnessConfiguration
from tth_types.probe_reuse import RecentProbes
from tth_types.split_api import CreateSessionRequest, ProbeRequest

from tth_antigravity.harness import probe as harness_probe
from tth_antigravity.service import KIND

if TYPE_CHECKING:
    from tests.conftest import FakeAdapter


async def _post(client: AsyncClient, path: str, body: Any) -> int:
    response = await client.post(path, data=body.model_dump_json(), content_type="application/json")
    return response.status_code


def _create(configuration: HarnessConfiguration) -> CreateSessionRequest:
    return CreateSessionRequest(
        mode="start",
        conversation_id=uuid4(),
        binding_id=uuid4(),
        configuration=configuration,
        adapter_version="test",
    )


def test_the_harness_probe_keeps_its_results_for_the_session_create() -> None:
    probes = [value for name, value in vars(harness_probe).items() if name.startswith("probe_")]
    assert probes
    assert all(isinstance(probe, RecentProbes) for probe in probes)


async def test_a_session_start_launches_the_harness_for_one_probe(
    fake_adapter: FakeAdapter, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Before 2026-11-17 the probe endpoint and the session create each
    launched the harness to probe it, moments apart."""
    capabilities = await fake_adapter.probe(
        HarnessConfiguration(kind=KIND, working_directory=str(tmp_path))
    )
    launched: list[str] = []

    @RecentProbes
    async def probe_harness(config: HarnessConfiguration) -> HarnessCapabilities:
        launched.append(config.working_directory)
        return capabilities

    monkeypatch.setattr(fake_adapter, "probe", probe_harness)
    client = AsyncClient()
    here = HarnessConfiguration(kind=KIND, working_directory=str(tmp_path))
    probe = ProbeRequest(configuration=here, adapter_version="test")

    assert await _post(client, "/v1/probe", probe) == 200
    assert await _post(client, "/v1/sessions", _create(here)) == 201
    assert launched == [str(tmp_path)]

    # Discovery through the probe endpoint is never answered from memory.
    assert await _post(client, "/v1/probe", probe) == 200
    assert launched == [str(tmp_path)] * 2

    # A create whose configuration was not probed probes it.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    other = here.model_copy(update={"working_directory": str(elsewhere)})
    assert await _post(client, "/v1/sessions", _create(other)) == 201
    assert launched == [str(tmp_path)] * 2 + [str(elsewhere)]
