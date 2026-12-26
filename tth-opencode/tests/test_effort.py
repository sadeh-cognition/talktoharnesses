"""Provider-neutral effort capability resolution."""

import pytest
from tth_types.enums import HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModelInfo,
)

from tth_opencode.shared.effort import effective_efforts, validate_effort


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
