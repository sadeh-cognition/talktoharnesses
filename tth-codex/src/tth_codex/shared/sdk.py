"""Errors of a harness driven through a Python SDK of a pinned version."""

from __future__ import annotations

from tth_types.enums import ErrorCode, IncompatibleReason
from tth_types.errors import DomainError


def sdk_missing(harness_label: str) -> DomainError:
    """The error of a harness whose SDK cannot be imported."""
    return DomainError(
        ErrorCode.PROVIDER_INCOMPATIBLE,
        f"{harness_label} SDK is not installed",
        details={"reason": IncompatibleReason.SDK_MISSING, "harness": harness_label},
    )


def require_version(*, package: str, installed: str, required: str, harness_label: str) -> None:
    """Fail unless an SDK package pinned to one version has it."""
    if installed != required:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            f"{harness_label} needs {package} {required}, not {installed}",
            details={
                "reason": IncompatibleReason.SDK_VERSION_MISMATCH,
                "harness": harness_label,
                "package": package,
                "installed_version": installed,
                "required_version": required,
            },
        )
