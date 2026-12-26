"""Errors of a harness driven through a Python SDK of a pinned version."""

from __future__ import annotations

from tth_types.enums import IncompatibleReason
from tth_types.errors import DomainError, incompatible


def sdk_missing(harness_label: str) -> DomainError:
    """The error of a harness whose SDK cannot be imported."""
    return incompatible(
        harness_label, IncompatibleReason.SDK_MISSING, f"{harness_label} SDK is not installed"
    )


def require_version(*, package: str, installed: str, required: str, harness_label: str) -> None:
    """Fail unless an SDK package pinned to one version has it."""
    if installed != required:
        raise incompatible(
            harness_label,
            IncompatibleReason.SDK_VERSION_MISMATCH,
            f"{harness_label} needs {package} {required}, not {installed}",
            package=package,
            installed_version=installed,
            required_version=required,
        )
