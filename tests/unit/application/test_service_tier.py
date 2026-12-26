"""Service tier resolution and validation against probed capabilities."""

from __future__ import annotations

import pytest

from talktoharnesses.domain import (
    DomainError,
    ErrorCode,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessKind,
)
from talktoharnesses.domain.models import HarnessModelInfo, HarnessServiceTierInfo
from talktoharnesses.providers.effort import effective_service_tiers, validate_service_tier

FAST = HarnessServiceTierInfo(id="priority", label="Fast", description="1.5x speed")
CAPABILITIES = HarnessCapabilities(
    kind=HarnessKind.CODEX,
    version="0.169.0",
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
    ("model", "service_tier", "advertised", "named"),
    (
        ("gpt-plain", "priority", [], "gpt-plain"),
        ("gpt-fast", "flex", ["priority"], "gpt-fast"),
        # The harness-wide tiers are the limit, so another model would not help.
        ("gpt-inherits", "flex", ["priority"], None),
    ),
)
def test_validate_service_tier_rejects_an_unadvertised_tier(
    model: str, service_tier: str, advertised: list[str], named: str | None
) -> None:
    with pytest.raises(DomainError) as exc:
        validate_service_tier(_configuration(model, service_tier), CAPABILITIES)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert (exc.value.details["value"], exc.value.details["supported"]) == (
        service_tier,
        advertised,
    )
    assert exc.value.details["model"] == named
