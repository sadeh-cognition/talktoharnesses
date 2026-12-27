"""A harness that does not answer its probe in time is named.

Vendored identically into every split (see scripts/check_split_drift.py).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from django.test import AsyncClient
from tth_types.enums import ErrorCode
from tth_types.harness import HarnessCapabilities, HarnessConfiguration
from tth_types.split_api import CreateSessionRequest, ProbeRequest, SplitError

from tth_antigravity import service
from tth_antigravity.shared.policy import RuntimePolicy

if TYPE_CHECKING:
    from tests.conftest import FakeAdapter


async def test_a_probe_that_hangs_is_a_timeout_of_the_harness(
    fake_adapter: FakeAdapter, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    async def hang(_config: HarnessConfiguration) -> HarnessCapabilities:
        await asyncio.Event().wait()
        raise AssertionError("never set")

    monkeypatch.setattr(fake_adapter, "probe", hang)
    monkeypatch.setattr(service, "_policy", RuntimePolicy(start_resume_timeout=0.01))
    configuration = HarnessConfiguration(kind=service.KIND, working_directory=str(tmp_path))
    client = AsyncClient()
    for path, body in (
        ("/v1/probe", ProbeRequest(configuration=configuration, adapter_version="test")),
        # A create that names no probe makes its own.
        (
            "/v1/sessions",
            CreateSessionRequest(
                mode="start",
                conversation_id=uuid4(),
                binding_id=uuid4(),
                configuration=configuration,
                adapter_version="test",
            ),
        ),
    ):
        response = await client.post(
            path, data=body.model_dump_json(), content_type="application/json"
        )
        assert response.status_code == 409
        error = SplitError.model_validate_json(response.content)
        assert error.code == ErrorCode.RUNTIME_TIMEOUT.value
        assert error.details == {"kind": service.KIND.value, "reason": "probe"}
