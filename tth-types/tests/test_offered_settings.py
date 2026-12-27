"""Configured settings resolved against probed capabilities."""

from __future__ import annotations

import pytest

from tth_types.enums import ErrorCode, HarnessKind, IncompatibleReason
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModeInfo,
    HarnessModelInfo,
    HarnessServiceTierInfo,
)
from tth_types.offered_settings import (
    effective_efforts,
    effective_service_tiers,
    selected_mode,
    split_provider_model,
    validate_effort,
    validate_mode,
    validate_model,
    validate_service_tier,
)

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


def test_model_efforts_override_global_and_empty_means_unsupported() -> None:
    global_efforts = (HarnessEffortInfo(id="medium", label="Medium"),)
    capabilities = HarnessCapabilities(
        kind=HarnessKind.OPENCODE,
        version="1",
        efforts=global_efforts,
        models=(
            HarnessModelInfo(id="inherits", efforts=None),
            HarnessModelInfo(id="unsupported", efforts=()),
        ),
    )

    assert effective_efforts(capabilities, "inherits") == global_efforts
    assert effective_efforts(capabilities, "unsupported") == ()
    with pytest.raises(DomainError, match="does not support"):
        validate_effort(
            HarnessConfiguration(
                kind=HarnessKind.OPENCODE,
                working_directory="/tmp",
                model="unsupported",
                effort="medium",
            ),
            capabilities,
        )


def test_a_refused_effort_names_the_model_only_when_its_own_list_is_the_limit() -> None:
    capabilities = HarnessCapabilities(
        kind=HarnessKind.OPENCODE,
        version="1",
        efforts=(HarnessEffortInfo(id="medium", label="Medium"),),
        models=(
            HarnessModelInfo(id="inherits", efforts=None),
            HarnessModelInfo(id="limited", efforts=(HarnessEffortInfo(id="low", label="Low"),)),
        ),
    )
    for model, named, supported in (
        ("inherits", None, ["medium"]),
        (None, None, ["medium"]),
        ("limited", "limited", ["low"]),
    ):
        with pytest.raises(DomainError) as exc:
            validate_effort(
                HarnessConfiguration(
                    kind=HarnessKind.OPENCODE,
                    working_directory="/tmp",
                    model=model,
                    effort="max",
                ),
                capabilities,
            )
        assert (exc.value.details["model"], exc.value.details["supported"]) == (named, supported)


def test_cursor_model_selector_uses_base_model_efforts() -> None:
    efforts = (HarnessEffortInfo(id="high", label="High"),)
    capabilities = HarnessCapabilities(
        kind=HarnessKind.CURSOR,
        version="1",
        models=(
            HarnessModelInfo(id="gpt-5.6-sol", efforts=efforts),
            HarnessModelInfo(id="auto", efforts=efforts),
        ),
    )

    assert effective_efforts(capabilities, "gpt-5.6-sol[context=1m]") == efforts
    # Cursor lists its default model as "auto".
    assert effective_efforts(capabilities, "default") == efforts
    validate_effort(
        HarnessConfiguration(
            kind=HarnessKind.CURSOR,
            working_directory="/tmp",
            model="gpt-5.6-sol[context=1m]",
            effort="high",
        ),
        capabilities,
    )


@pytest.mark.parametrize(
    ("mode", "selected"), [(None, None), ("", None), ("default", None), ("plan", "plan")]
)
def test_the_default_mode_selects_none(mode: str | None, selected: str | None) -> None:
    assert selected_mode(mode) == selected


@pytest.mark.parametrize("listed", [(), (HarnessModeInfo(id="plan"),)])
def test_every_harness_takes_its_default_mode_but_no_unlisted_one(
    listed: tuple[HarnessModeInfo, ...],
) -> None:
    capabilities = HarnessCapabilities(kind=HarnessKind.CURSOR, version="1", modes=listed)
    configuration = HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp")
    for mode in (None, "", "default", *(info.id for info in listed)):
        validate_mode(configuration.model_copy(update={"mode": mode}), capabilities)
    with pytest.raises(DomainError) as exc:
        validate_mode(configuration.model_copy(update={"mode": "ask"}), capabilities)
    assert (exc.value.details["setting"], exc.value.details["value"]) == ("mode", "ask")
    assert exc.value.details["supported"] == [info.id for info in listed]


def test_a_model_is_refused_by_the_id_the_harness_would_list_it_under() -> None:
    capabilities = HarnessCapabilities(
        kind=HarnessKind.CURSOR,
        version="1",
        models=(HarnessModelInfo(id="auto"), HarnessModelInfo(id="composer-2.5")),
    )
    configuration = HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp")
    for model in (None, "", "default", "composer-2.5[fast=false]"):
        validate_model(configuration.model_copy(update={"model": model}), capabilities)
    with pytest.raises(DomainError) as exc:
        validate_model(configuration.model_copy(update={"model": "gpt-5[fast=true]"}), capabilities)
    assert (exc.value.details["setting"], exc.value.details["value"]) == ("model", "gpt-5")


def test_a_model_is_split_at_its_first_slash() -> None:
    assert split_provider_model(HarnessKind.OPENCODE, "openrouter/anthropic/claude") == (
        "openrouter",
        "anthropic/claude",
    )


@pytest.mark.parametrize("model", ["", "gpt-5", "/gpt-5", "openai/"])
def test_a_model_without_its_provider_is_refused(model: str) -> None:
    with pytest.raises(DomainError) as exc:
        split_provider_model(HarnessKind.PRIME_AGENT, model)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert exc.value.details == {
        "kind": "prime_agent",
        "reason": IncompatibleReason.MODEL_WITHOUT_PROVIDER,
        "model": model,
    }
