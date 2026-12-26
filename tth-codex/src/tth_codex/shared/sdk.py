"""Errors of a harness driven through a Python SDK of a pinned version."""

from __future__ import annotations

from tth_types.enums import HarnessKind, IncompatibleReason
from tth_types.errors import DomainError, incompatible


def sdk_missing(kind: HarnessKind) -> DomainError:
    """The error of a harness whose SDK cannot be imported."""
    return incompatible(kind, IncompatibleReason.SDK_MISSING, f"{kind.value} SDK is not installed")


def require_version(*, package: str, installed: str, required: str, kind: HarnessKind) -> None:
    """Fail unless an SDK package pinned to one version has it."""
    if installed != required:
        raise incompatible(
            kind,
            IncompatibleReason.SDK_VERSION_MISMATCH,
            f"{kind.value} needs {package} {required}, not {installed}",
            package=package,
            installed_version=installed,
            required_version=required,
        )
