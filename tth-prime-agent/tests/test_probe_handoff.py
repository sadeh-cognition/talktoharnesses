"""A session create goes on with the probe the proxy made just before it.

Vendored identically into every split (see scripts/check_split_drift.py).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import pytest
from django.test import AsyncClient
from tth_types.harness import HarnessCapabilities, HarnessConfiguration
from tth_types.split_api import CreateSessionRequest, ProbeRequest, ProbeResponse

from tth_prime_agent.service import KIND
from tth_prime_agent.shared.probe_handoff import PROBE_HANDOFF_SECONDS, ProbeHandoff

if TYPE_CHECKING:
    from tests.conftest import FakeAdapter


async def _post(client: AsyncClient, path: str, body: Any) -> Any:
    return await client.post(path, data=body.model_dump_json(), content_type="application/json")


def _create(configuration: HarnessConfiguration, probe_id: UUID | None) -> CreateSessionRequest:
    return CreateSessionRequest(
        mode="start",
        conversation_id=uuid4(),
        binding_id=uuid4(),
        configuration=configuration,
        adapter_version="test",
        probe_id=probe_id,
    )


async def test_a_session_start_launches_the_harness_for_one_probe(
    fake_adapter: FakeAdapter, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Before 2026-11-17 the probe endpoint and the session create each
    launched the harness to probe it, moments apart."""
    configuration = HarnessConfiguration(kind=KIND, working_directory=str(tmp_path))
    capabilities = await fake_adapter.probe(configuration)
    launched: list[str] = []

    async def probe_harness(config: HarnessConfiguration) -> HarnessCapabilities:
        launched.append(config.working_directory)
        return capabilities

    monkeypatch.setattr(fake_adapter, "probe", probe_harness)
    client = AsyncClient()
    probed = await _post(
        client, "/v1/probe", ProbeRequest(configuration=configuration, adapter_version="test")
    )
    assert probed.status_code == 200
    probe_id = ProbeResponse.model_validate_json(probed.content).probe_id
    assert probe_id is not None
    created = await _post(client, "/v1/sessions", _create(configuration, probe_id))
    assert created.status_code == 201
    assert launched == [str(tmp_path)]

    # A probe is handed over once: a create naming it again, or naming none, probes.
    for again in (probe_id, None):
        created = await _post(client, "/v1/sessions", _create(configuration, again))
        assert created.status_code == 201
    assert launched == [str(tmp_path)] * 3


def test_a_kept_probe_is_taken_once_and_not_after_it_expired() -> None:
    now = [0.0]
    probes = ProbeHandoff[str](clock=lambda: now[0])
    kept = probes.keep("probed")
    assert probes.take(None) is None
    assert probes.take(uuid4()) is None
    assert probes.take(kept) == "probed"
    assert probes.take(kept) is None
    late = probes.keep("probed")
    now[0] += PROBE_HANDOFF_SECONDS
    assert probes.take(late) is None
