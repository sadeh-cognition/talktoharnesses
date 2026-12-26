"""Secret-safe DomainError HTTP mapping (Phase 9 WP4)."""

from __future__ import annotations

import json

import pytest

from talktoharnesses.django.api.errors import domain_error_response
from talktoharnesses.domain.enums import ErrorCode
from talktoharnesses.domain.errors import DomainError, public_message


def test_domain_error_does_not_echo_scary_message() -> None:
    secret = "SECRET_TOKEN=sk-live-provider-dump argv=['rm','-rf']"
    response = domain_error_response(DomainError(ErrorCode.PROTOCOL_ERROR, secret))
    body = json.loads(response.content)
    assert response.status_code == 409
    assert body["code"] == ErrorCode.PROTOCOL_ERROR.value
    assert body["message"] == public_message(ErrorCode.PROTOCOL_ERROR)
    assert secret not in body["message"]
    assert "SECRET" not in response.content.decode()
    assert "sk-live" not in response.content.decode()


def test_provider_incompatible_uses_generic_message() -> None:
    response = domain_error_response(
        DomainError(ErrorCode.PROVIDER_INCOMPATIBLE, "adapter said: /home/user/.env leaked")
    )
    body = json.loads(response.content)
    assert body["code"] == ErrorCode.PROVIDER_INCOMPATIBLE.value
    assert body["message"] == public_message(ErrorCode.PROVIDER_INCOMPATIBLE)
    assert "/home/user" not in body["message"]


@pytest.mark.parametrize("reason", ["authentication_required", "authentication_failed"])
def test_provider_authentication_failure_has_safe_actionable_message(reason: str) -> None:
    response = domain_error_response(
        DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "SECRET_TOKEN=private-provider-output",
            details={"reason": reason, "token": "private-token"},
        )
    )
    assert json.loads(response.content) == {
        "code": "provider_incompatible",
        "message": (
            "harness authentication failed; refresh the provider credentials on the TTH host"
        ),
    }


def test_provider_version_mismatch_includes_safe_versions() -> None:
    response = domain_error_response(
        DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "unknown grok release",
            details={
                "provider": "Grok",
                "installed_version": "1.0.3 (1a29d5bc12) [stable]",
                "supported_versions": ["1.0.0 (3cd0d0cbce) [stable]"],
            },
        )
    )

    assert json.loads(response.content) == {
        "code": ErrorCode.PROVIDER_INCOMPATIBLE.value,
        "message": (
            "Grok version 1.0.3 (1a29d5bc12) [stable] is incompatible; "
            "supported versions: 1.0.0 (3cd0d0cbce) [stable]"
        ),
    }


def test_provider_version_mismatch_does_not_echo_untrusted_values() -> None:
    response = domain_error_response(
        DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "unknown release",
            details={
                "provider": "Grok",
                "installed_version": "1.0.3; SECRET_TOKEN=sk-live",
                "supported_versions": ["1.0.0"],
            },
        )
    )

    body = json.loads(response.content)
    assert body["message"] == public_message(ErrorCode.PROVIDER_INCOMPATIBLE)
    assert "SECRET" not in body["message"]


def test_sandbox_path_not_mounted_maps_to_400_with_clear_message() -> None:
    response = domain_error_response(
        DomainError(
            ErrorCode.SANDBOX_PATH_NOT_MOUNTED,
            "/srv/elsewhere is not mounted into the grok sandbox",
            details={"kind": "grok", "path": "/srv/elsewhere", "reason": "path_not_mounted"},
        )
    )
    body = json.loads(response.content)
    assert response.status_code == 400
    assert body["code"] == "sandbox_path_not_mounted"
    assert "not mounted into the harness sandbox" in body["message"]
    # The raw path never leaks through the public message.
    assert "/srv/elsewhere" not in body["message"]


def test_not_found_and_auth_remain_stable() -> None:
    missing = domain_error_response(DomainError(ErrorCode.NOT_FOUND, "conversation xyz missing"))
    assert missing.status_code == 404
    assert json.loads(missing.content) == {
        "code": "not_found",
        "message": "not found",
    }

    invalid = domain_error_response(
        DomainError(ErrorCode.INVALID_STATE, "internal state not found")
    )
    assert invalid.status_code == 422
    assert json.loads(invalid.content)["code"] == ErrorCode.INVALID_STATE.value


def test_worker_not_ready_is_a_retryable_503() -> None:
    response = domain_error_response(
        DomainError(
            ErrorCode.WORKER_UNAVAILABLE,
            "command worker is not ready",
            details={"readiness": {"worker_lease": False}, "retry_after_seconds": 2.5},
        )
    )
    assert response.status_code == 503
    assert response["Retry-After"] == "3"
    assert json.loads(response.content) == {
        "code": "worker_unavailable",
        "message": public_message(ErrorCode.WORKER_UNAVAILABLE),
    }


def test_internal_worker_lease_error_is_not_a_retryable_503() -> None:
    response = domain_error_response(
        DomainError(ErrorCode.WORKER_LEASE_UNAVAILABLE, "worker lease unavailable")
    )
    assert response.status_code == 409
    assert "Retry-After" not in response


def test_invalid_executable_maps_to_actionable_409_without_leaking_paths() -> None:
    response = domain_error_response(
        DomainError(
            ErrorCode.INVALID_EXECUTABLE,
            "agy not found on PATH",
            details={
                "reason": "not_found_on_path",
                "kind": "antigravity",
                "executable": "agy",
                "variable": "TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE",
            },
        )
    )
    assert response.status_code == 409
    assert json.loads(response.content) == {
        "code": "invalid_executable",
        "message": (
            "the agy CLI for antigravity was not found on PATH on the TalkToHarnesses host; "
            "install agy on PATH or set TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE"
        ),
    }

    override_response = domain_error_response(
        DomainError(
            ErrorCode.INVALID_EXECUTABLE,
            r"executable not found: C:\Users\alice\missing\agy.exe",
            details={
                "reason": "not_found",
                "kind": "antigravity",
                "executable": "agy",
                "variable": "TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE",
                "path": r"C:\Users\alice\missing\agy.exe",
            },
        )
    )
    override_body = json.loads(override_response.content)
    assert override_response.status_code == 409
    assert override_body["code"] == "invalid_executable"
    assert "TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE" in override_body["message"]
    assert "alice" not in override_body["message"]


def test_provider_incompatible_platform_mismatch_names_supported_platforms() -> None:
    response = domain_error_response(
        DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "antigravity release not supported on this platform",
            details={
                "harness": "antigravity",
                "platform": "win32",
                "supported_platforms": ["linux"],
            },
        )
    )
    assert response.status_code == 409
    assert json.loads(response.content) == {
        "code": "provider_incompatible",
        "message": "antigravity is not supported on win32; supported platforms: linux",
    }
