"""A harness that does not answer in time is named, with what it was doing.

Vendored identically into every split (see scripts/check_split_drift.py).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

import pytest
from django.test import AsyncClient
from tth_types.enums import ErrorCode
from tth_types.harness import HarnessConfiguration
from tth_types.split_api import CreateSessionRequest, ProbeRequest, SplitError

from tth_prime_agent import service
from tth_prime_agent.shared.policy import RuntimePolicy

if TYPE_CHECKING:
    from tests.conftest import FakeAdapter


@pytest.mark.parametrize(
    ("hanging", "mode"),
    [
        ("probe", None),
        # A create that names no probe makes its own.
        ("probe", "start"),
        ("start", "start"),
        ("resume", "resume"),
    ],
)
async def test_a_harness_that_hangs_is_a_timeout_of_that_harness(
    fake_adapter: FakeAdapter,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    hanging: str,
    mode: Literal["start", "resume"] | None,
) -> None:
    async def hang(_request: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(fake_adapter, hanging, hang)
    monkeypatch.setattr(service, "_policy", RuntimePolicy(start_resume_timeout=0.05))
    configuration = HarnessConfiguration(kind=service.KIND, working_directory=str(tmp_path))
    body = (
        ProbeRequest(configuration=configuration, adapter_version="test")
        if mode is None
        else CreateSessionRequest(
            mode=mode,
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=configuration,
            adapter_version="test",
            native_session_id="native" if mode == "resume" else None,
        )
    )
    response = await AsyncClient().post(
        "/v1/probe" if mode is None else "/v1/sessions",
        data=body.model_dump_json(),
        content_type="application/json",
    )
    assert response.status_code == 409
    error = SplitError.model_validate_json(response.content)
    assert error.code == ErrorCode.RUNTIME_TIMEOUT.value
    assert error.details == {"kind": service.KIND.value, "reason": hanging}
