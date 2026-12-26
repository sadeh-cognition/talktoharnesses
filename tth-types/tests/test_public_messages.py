"""Safe public message formatting for executable and compatibility errors."""

from __future__ import annotations

import pytest

from tth_types.enums import (
    ErrorCode,
    ExecutableReason,
    HarnessKind,
    HarnessSetting,
    IncompatibleReason,
)
from tth_types.errors import unsupported_setting
from tth_types.public_messages import (
    _EXECUTABLE_REASONS,
    _INCOMPATIBLE_REASONS,
    public_message,
)

_VARIABLE = "TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE"
_AGY = {"kind": "antigravity", "executable": "agy"}
_AGY_BY_VARIABLE = {**_AGY, "variable": _VARIABLE, "variable_set": True}
_CLI = "the agy CLI"


def _executable(reason: str, **details: object) -> str:
    return public_message(ErrorCode.INVALID_EXECUTABLE, details={"reason": reason, **details})


def test_a_cli_missing_from_path_is_named_with_both_remedies() -> None:
    assert _executable("not_found_on_path", **_AGY, variable=_VARIABLE) == (
        f"{_CLI} was not found on PATH where the harness runs; "
        f"install it there or set {_VARIABLE} to its path"
    )


def test_a_variable_is_named_only_when_it_names_the_cli_in_use() -> None:
    assert _executable("not_executable", **_AGY, variable=_VARIABLE, variable_set=False) == (
        f"{_CLI} is not executable by the user the harness runs as"
    )
    assert _executable("not_executable", **_AGY_BY_VARIABLE) == (
        f"{_CLI}, named by {_VARIABLE}, is not executable by the user the harness runs as"
    )


@pytest.mark.parametrize("configured", [True, False])
def test_an_executable_of_another_user_says_how_to_fix_it(configured: bool) -> None:
    message = public_message(
        ErrorCode.EXECUTABLE_OWNER_MISMATCH,
        details={
            "reason": "owner_mismatch",
            **_AGY,
            "variable": _VARIABLE,
            "variable_set": configured,
        },
    )
    named = f"{_CLI}, named by {_VARIABLE}," if configured else _CLI
    assert message == (
        f"{named} belongs to another user than the one the harness runs as; "
        f"install it as that user, or set {_VARIABLE} to a copy that user owns"
    )


def test_every_reason_has_its_wording() -> None:
    assert set(_EXECUTABLE_REASONS) == set(ExecutableReason)
    assert set(_INCOMPATIBLE_REASONS) == set(IncompatibleReason)


@pytest.mark.parametrize("reason", sorted(_EXECUTABLE_REASONS))
@pytest.mark.parametrize("names", [{}, _AGY, _AGY_BY_VARIABLE])
def test_no_executable_message_shows_a_host_path(reason: str, names: dict[str, object]) -> None:
    path = r"C:\Users\alice\agy.exe"
    message = _executable(reason, **names, path=path, resolved=path)
    assert message != "invalid executable"
    assert "alice" not in message
    assert "{" not in message


def test_unchecked_values_never_reach_an_executable_message() -> None:
    message = _executable(
        "not_found_on_path",
        kind="antigravity",
        executable="/home/alice/bin/agy",
        variable="lower; rm -rf",
    )
    assert message.startswith("the harness executable was not found on PATH")
    assert "alice" not in message
    assert "rm -rf" not in message


@pytest.mark.parametrize("details", [None, {}, {"reason": "unknown"}, {"reason": 3}])
def test_an_unexplained_executable_error_stays_generic(details: dict[str, object] | None) -> None:
    assert public_message(ErrorCode.INVALID_EXECUTABLE, details=details) == "invalid executable"


def test_an_unsupported_platform_names_the_supported_ones() -> None:
    details = {
        "reason": "unsupported_platform",
        "harness": "antigravity",
        "platform": "win32",
        "supported_platforms": ["linux"],
    }
    assert public_message(ErrorCode.PROVIDER_INCOMPATIBLE, details=details) == (
        "antigravity is not supported on win32; supported platforms: linux"
    )
    for unsafe in ({"platform": "win32; rm -rf"}, {"supported_platforms": ["linux", "a b"]}):
        message = public_message(ErrorCode.PROVIDER_INCOMPATIBLE, details={**details, **unsafe})
        assert message == "provider incompatible"


def test_a_version_below_the_floor_names_the_minimum() -> None:
    details = {
        "reason": "below_floor",
        "harness": "antigravity",
        "probed_version": "1.2.0",
        "floor_version": "1.4.12",
    }
    assert public_message(ErrorCode.PROVIDER_INCOMPATIBLE, details=details) == (
        "antigravity version 1.2.0 is below the minimum supported version 1.4.12"
    )


def test_a_faulty_compatibility_document_is_not_reported_as_the_hosts_platform() -> None:
    message = public_message(
        ErrorCode.PROVIDER_INCOMPATIBLE,
        details={
            "harness": "antigravity",
            "platform": "darwin",
            "supported_platforms": ["linux"],
        },
    )
    assert message == "provider incompatible"


@pytest.mark.parametrize("reason", sorted(_INCOMPATIBLE_REASONS))
def test_an_incompatible_cli_is_explained_without_its_output(reason: str) -> None:
    details = {
        "reason": reason,
        "stderr": "sk-live",
        "version_stdout": "sk-live",
        "platform": "win32",
        "supported_platforms": ["linux"],
        "probed_version": "1.0",
        "floor_version": "2.0",
        "package": "sdk",
        "installed_version": "1.0",
        "required_version": "2.0",
        "setting": "effort",
        "value": "sk-live; rm -rf",
    }
    for harness in ("cursor", "sk-live; rm -rf"):
        message = public_message(
            ErrorCode.PROVIDER_INCOMPATIBLE, details={**details, "harness": harness}
        )
        assert message != "provider incompatible"
        assert "sk-live" not in message
        assert "{" not in message


def test_failed_model_discovery_names_the_cli_and_the_fix() -> None:
    assert public_message(
        ErrorCode.PROVIDER_INCOMPATIBLE,
        details={"reason": "model_discovery_failed", "harness": "cursor", "returncode": 1},
    ) == (
        "the cursor CLI failed to list its models; check that it is signed in and "
        "runs where the harness runs"
    )


def test_another_sdk_version_names_both_versions() -> None:
    details = {
        "reason": "sdk_version_mismatch",
        "harness": "codex",
        "package": "openai-codex",
        "installed_version": "0.168.0",
        "required_version": "0.169.0",
    }
    assert public_message(ErrorCode.PROVIDER_INCOMPATIBLE, details=details) == (
        "openai-codex 0.168.0 is installed where the harness runs, but 0.169.0 is required; "
        "rebuild the harness's image or install that version there"
    )
    for name in ("package", "installed_version", "required_version"):
        message = public_message(
            ErrorCode.PROVIDER_INCOMPATIBLE, details={**details, name: "sk-live; rm -rf"}
        )
        assert message == "provider incompatible"


@pytest.mark.parametrize(
    ("setting", "value", "supported", "expected"),
    [
        (
            HarnessSetting.EFFORT,
            "max",
            ["low", "high"],
            'codex does not offer the effort "max"; choose one of: low, high',
        ),
        (
            HarnessSetting.SERVICE_TIER,
            "priority",
            [],
            'codex does not offer the service tier "priority"; leave the service tier unset',
        ),
        (
            HarnessSetting.MODEL,
            "org/model-9[fast=true]",
            [f"model-{number}" for number in range(9)],
            'codex does not offer the model "org/model-9[fast=true]"; choose one it lists',
        ),
        (
            HarnessSetting.MODE,
            "/home/alice; rm -rf",
            ["read_only", "/home/alice"],
            "codex does not offer the requested mode",
        ),
    ],
)
def test_a_refused_setting_names_it_and_what_to_choose(
    setting: HarnessSetting, value: str, supported: list[str], expected: str
) -> None:
    error = unsupported_setting(HarnessKind.CODEX, setting, value, supported=supported)
    assert error.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert public_message(error.code, details=error.details) == expected
