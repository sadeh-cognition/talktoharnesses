"""Service tier resolution and validation against probed capabilities."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tests.runtime.memory_persistence import MemoryPersistence

from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.domain import (
    DomainError,
    ErrorCode,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessKind,
)
from talktoharnesses.domain.models import HarnessModelInfo, HarnessServiceTierInfo
from talktoharnesses.providers.effort import effective_service_tiers, validate_service_tier
from talktoharnesses.providers.registry import AdapterRegistry
from talktoharnesses.runtime.manager import RuntimeManager

FAST = HarnessServiceTierInfo(id="priority", label="Fast", description="1.5x speed")
CAPABILITIES = HarnessCapabilities(
    kind=HarnessKind.CODEX,
    version="0.163.0",
    models=(
        HarnessModelInfo(id="gpt-fast", service_tiers=(FAST,)),
        HarnessModelInfo(id="gpt-plain", service_tiers=()),
        HarnessModelInfo(id="gpt-inherits"),
    ),
    service_tiers=(FAST,),
)


def _configuration(model: str | None, service_tier: str | None) -> HarnessConfiguration:
    return HarnessConfiguration(
        kind=HarnessKind.CODEX,
        working_directory="/tmp",
        model=model,
        service_tier=service_tier,
    )


@pytest.mark.parametrize(
    ("model", "expected"),
    (
        ("gpt-fast", ("priority",)),
        ("gpt-plain", ()),
        # A model listing no tiers of its own, the default model and an
        # unlisted one all take the harness-wide tiers.
        ("gpt-inherits", ("priority",)),
        (None, ("priority",)),
        ("gpt-unlisted", ("priority",)),
    ),
)
def test_effective_service_tiers(model: str | None, expected: tuple[str, ...]) -> None:
    assert tuple(tier.id for tier in effective_service_tiers(CAPABILITIES, model)) == expected


@pytest.mark.parametrize(
    ("model", "service_tier"),
    (("gpt-fast", "priority"), ("gpt-plain", None), (None, "priority")),
)
def test_validate_service_tier_accepts_an_advertised_or_absent_tier(
    model: str | None, service_tier: str | None
) -> None:
    validate_service_tier(_configuration(model, service_tier), CAPABILITIES)


@pytest.mark.parametrize(
    ("model", "service_tier", "advertised"),
    (("gpt-plain", "priority", []), ("gpt-fast", "flex", ["priority"])),
)
def test_validate_service_tier_rejects_an_unadvertised_tier(
    model: str, service_tier: str, advertised: list[str]
) -> None:
    with pytest.raises(DomainError) as exc:
        validate_service_tier(_configuration(model, service_tier), CAPABILITIES)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert exc.value.details == {
        "service_tier": service_tier,
        "advertised_service_tiers": advertised,
    }


class _CodexProbe:
    kind = HarnessKind.CODEX

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        del config
        return CAPABILITIES


class _Publisher:
    async def publish(self, *_args: object, **_kwargs: object) -> None:
        return None


def _service() -> TalkToHarnessesService:
    persistence = MemoryPersistence()
    registry = AdapterRegistry()
    registry.register(HarnessKind.CODEX, lambda: _CodexProbe())  # type: ignore[arg-type, return-value]

    def clock() -> datetime:
        return datetime(2026, 11, 3, tzinfo=UTC)

    runtime = RuntimeManager(persistence, registry, clock=clock)
    return TalkToHarnessesService(persistence, registry, _Publisher(), clock, runtime)  # type: ignore[arg-type]


async def test_probe_keeps_a_harness_on_an_advertised_tier() -> None:
    service = _service()
    harness = await service.create_harness(
        "owner", name="fast", configuration=_configuration("gpt-fast", "priority")
    )
    probe = await service.probe_harness("owner", harness.id)
    assert probe.capabilities.models[0].service_tiers == (FAST,)
    assert harness.configuration.service_tier == "priority"


async def test_probe_refuses_a_tier_the_model_does_not_offer() -> None:
    service = _service()
    harness = await service.create_harness(
        "owner", name="plain", configuration=_configuration("gpt-plain", "priority")
    )
    with pytest.raises(DomainError) as exc:
        await service.probe_harness("owner", harness.id)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert exc.value.details["advertised_service_tiers"] == []
