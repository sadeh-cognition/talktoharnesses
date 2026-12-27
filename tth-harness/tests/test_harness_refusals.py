"""What ``tth-harness`` says when it cannot be probed or a turn cannot run."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from tth_types.adapter import StartSessionRequest, TurnRequest
from tth_types.enums import HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration, LaunchSnapshot
from tth_types.public_messages import public_message

from tth_harness.harness import compatibility
from tth_harness.harness.adapter import TthHarnessAdapter


def _refuse_connection(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def _answer_unavailable(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(503)


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", [_refuse_connection, _answer_unavailable])
async def test_a_probe_names_a_relay_that_does_not_answer(
    tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    adapter = TthHarnessAdapter(transport=httpx.MockTransport(handler))
    with pytest.raises(DomainError) as exc:
        await adapter.probe(
            HarnessConfiguration(kind=HarnessKind.HARNESS, working_directory=str(tmp_path))
        )
    assert public_message(exc.value.code, details=exc.value.details).startswith(
        "the TalkToHarnesses provider relay did not list the model providers of tth-harness; "
    )


def test_a_platform_the_harness_does_not_publish_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(compatibility, "sys", SimpleNamespace(platform="darwin"))
    with pytest.raises(DomainError, match="not supported on this platform"):
        compatibility.load_harness_compatibility().to_capabilities(
            models=(), providers=(), modes=()
        )


@pytest.mark.asyncio
async def test_a_probe_names_a_mode_it_does_not_offer(tmp_path: Path) -> None:
    with pytest.raises(DomainError) as exc:
        await TthHarnessAdapter().probe(
            HarnessConfiguration(
                kind=HarnessKind.HARNESS, working_directory=str(tmp_path), mode="plan"
            )
        )
    assert public_message(exc.value.code, details=exc.value.details) == (
        'tth-harness does not offer the mode "plan"; choose one of: code, model'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (None, "tth-harness has no model to run; "),
        ("gpt-5", "tth-harness needs a model named <provider>/<model>; "),
        ("acme/gpt-5", 'tth-harness does not offer the provider "acme"; choose one'),
    ],
)
async def test_a_turn_without_a_usable_model_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str | None, expected: str
) -> None:
    monkeypatch.setenv("TTH_HARNESS_SESSIONS_DIR", str(tmp_path / "sessions"))
    adapter = TthHarnessAdapter(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={"providers": []}))
    )
    config = HarnessConfiguration(
        kind=HarnessKind.HARNESS, working_directory=str(tmp_path), model=model, mode="model"
    )
    caps = await adapter.probe(config)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=LaunchSnapshot(
                harness_version=caps.version,
                working_directory=str(tmp_path),
                adapter_version="test",
                capabilities=caps,
            ),
        )
    )
    with pytest.raises(DomainError) as exc:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hello"))
    assert public_message(exc.value.code, details=exc.value.details).startswith(expected)
    await adapter.close(session)
