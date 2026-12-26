"""Safe public message formatting for executable and compatibility errors."""

from __future__ import annotations

import pytest

from tth_types.enums import ErrorCode
from tth_types.errors import public_message


def test_invalid_executable_not_found_on_path_names_cli_and_override() -> None:
    message = public_message(
        ErrorCode.INVALID_EXECUTABLE,
        details={
            "reason": "not_found_on_path",
            "kind": "antigravity",
            "executable": "agy",
            "variable": "TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE",
        },
    )
    assert message == (
        "the agy CLI for antigravity was not found on PATH on the TalkToHarnesses host; "
        "install agy on PATH or set TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE"
    )


@pytest.mark.parametrize(
    ("reason", "expected_fragment"),
    [
        ("not_found", "was not found"),
        ("not_a_file", "is not a regular file"),
        ("not_executable", "is not executable"),
    ],
)
def test_invalid_executable_override_problems_never_leak_host_paths(
    reason: str, expected_fragment: str
) -> None:
    message = public_message(
        ErrorCode.INVALID_EXECUTABLE,
        details={
            "reason": reason,
            "kind": "antigravity",
            "executable": "agy",
            "variable": "TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE",
            "path": r"C:\Users\secret\bin\agy.exe",
        },
    )
    assert expected_fragment in message
    assert "TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE" in message
    assert "antigravity" in message
    assert "secret" not in message
    assert "C:\\" not in message


def test_invalid_executable_windows_and_spawn_reasons() -> None:
    assert "pywin32" in public_message(
        ErrorCode.INVALID_EXECUTABLE,
        details={"reason": "pywin32_missing", "path": r"C:\Users\alice\agy.exe"},
    )
    ownership = public_message(
        ErrorCode.INVALID_EXECUTABLE,
        details={
            "reason": "ownership_unreadable",
            "kind": "antigravity",
            "executable": "agy",
            "path": r"C:\Users\alice\agy.exe",
        },
    )
    assert "cannot read file ownership" in ownership
    assert "agy" in ownership
    assert "alice" not in ownership

    batch = public_message(
        ErrorCode.INVALID_EXECUTABLE,
        details={"reason": "batch_file_unsafe_args", "path": r"C:\Users\alice\agy.cmd"},
    )
    assert "Windows batch file" in batch
    assert "alice" not in batch

    spawn = public_message(
        ErrorCode.INVALID_EXECUTABLE,
        details={
            "reason": "spawn_failed",
            "kind": "antigravity",
            "executable": r"C:\Users\alice\agy.exe",
        },
    )
    assert spawn == "failed to run the antigravity CLI on the TalkToHarnesses host"
    assert "alice" not in spawn


def test_invalid_executable_rejects_untrusted_values() -> None:
    assert (
        public_message(
            ErrorCode.INVALID_EXECUTABLE,
            details={
                "reason": "not_found_on_path",
                "kind": "antigravity",
                "executable": "/home/secret/bin/agy",
                "variable": "TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE",
            },
        )
        == "invalid executable"
    )
    assert public_message(ErrorCode.INVALID_EXECUTABLE) == "invalid executable"


def test_provider_incompatible_platform_and_floor_messages() -> None:
    platform_message = public_message(
        ErrorCode.PROVIDER_INCOMPATIBLE,
        details={
            "harness": "antigravity",
            "platform": "win32",
            "supported_platforms": ["linux"],
        },
    )
    assert platform_message == "antigravity is not supported on win32; supported platforms: linux"

    floor_message = public_message(
        ErrorCode.PROVIDER_INCOMPATIBLE,
        details={
            "harness": "antigravity",
            "probed_version": "1.2.0",
            "floor_version": "1.4.12",
        },
    )
    assert (
        floor_message == "antigravity version 1.2.0 is below the minimum supported version 1.4.12"
    )

    # Untrusted values fall back cleanly.
    unsafe = public_message(
        ErrorCode.PROVIDER_INCOMPATIBLE,
        details={
            "harness": "antigravity; SECRET=1",
            "platform": "win32; rm -rf",
            "supported_platforms": ["linux"],
        },
    )
    assert unsafe == "provider incompatible"
    assert "SECRET" not in unsafe
