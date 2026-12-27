"""Domain error type with stable error codes."""

from __future__ import annotations

import errno
from collections.abc import Iterable, Mapping
from typing import Any, Final

from tth_types.enums import ErrorCode, HarnessKind, HarnessSetting, IncompatibleReason


class DomainError(Exception):
    """Raised when a pure transition or contract check fails."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details: dict[str, Any] = dict(details or {})
        super().__init__(message)

    def __repr__(self) -> str:
        return (
            f"DomainError(code={self.code!r}, message={self.message!r}, details={self.details!r})"
        )


# How a refused fork or thread reads once a harness CLI or the Python runtime
# has worded it: Rust's and libc's EAGAIN text, and CPython's thread error.
_PROCESS_LIMIT_TEXTS: Final = (
    "resource temporarily unavailable",
    "can't start new thread",
)


def names_process_limit(text: str) -> bool:
    """Whether ``text``, an error or what a CLI printed, tells of a refused fork or thread."""
    lowered = text.lower()
    return any(marker in lowered for marker in _PROCESS_LIMIT_TEXTS)


def process_limit_reached(exc: BaseException) -> bool:
    """Whether ``exc``, or an error it was raised from, is a refused fork or thread.

    A sandbox's pids limit counts threads, so a harness CLI that spawns many
    meets it as EAGAIN while starting, whatever it was doing at the time
    (Codex reports it as failing to open its state database). The CLI's own
    wording arrives as text in a transport error, so the text is checked too.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno == errno.EAGAIN:
            return True
        if names_process_limit(str(current)):
            return True
        current = current.__cause__ or current.__context__
    return False


def process_limit_error(kind: HarnessKind, message: str, /, **details: object) -> DomainError:
    """The error of a sandbox with no process left for ``kind``'s CLI."""
    return DomainError(
        ErrorCode.SANDBOX_UNAVAILABLE,
        message,
        details={**details, "kind": kind.value, "reason": "process_limit_reached"},
    )


def incompatible(
    kind: HarnessKind,
    reason: IncompatibleReason | None,
    message: str,
    /,
    **details: object,
) -> DomainError:
    """The error of a harness that cannot be used for ``reason``.

    ``public_message`` words the reason from ``details``; ``None`` is for a
    failure the split handles itself, so no client is shown it.
    """
    return DomainError(
        ErrorCode.PROVIDER_INCOMPATIBLE,
        message,
        details={**details, "reason": reason, "kind": kind.value},
    )


def unsupported_setting(
    kind: HarnessKind,
    setting: HarnessSetting,
    value: str | None,
    *,
    supported: Iterable[str],
    model: str | None = None,
) -> DomainError:
    """The error of a configured value the harness does not offer.

    ``supported`` is what it does offer; nothing means the setting must stay
    unset. ``model`` is the selected model when the offer depends on it.
    """
    return incompatible(
        kind,
        IncompatibleReason.UNSUPPORTED_SETTING,
        f"{kind.value} does not support the requested {setting}",
        setting=setting,
        value=value,
        supported=list(supported),
        model=model,
    )


def require_offered(
    kind: HarnessKind,
    setting: HarnessSetting,
    value: str | None,
    offered: Iterable[str],
    *,
    model: str | None = None,
) -> None:
    """Refuse a configured value that is not among those ``offered``.

    ``None`` leaves the setting unset, which every harness accepts. ``model`` is
    as in ``unsupported_setting``.
    """
    supported = list(offered)
    if value is not None and value not in supported:
        raise unsupported_setting(kind, setting, value, supported=supported, model=model)


def conflicting_settings(
    kind: HarnessKind, setting: HarnessSetting, value: str | None, *, other: HarnessSetting
) -> DomainError:
    """The error of a value the harness offers, but not together with ``other``."""
    return incompatible(
        kind,
        IncompatibleReason.CONFLICTING_SETTINGS,
        f"{kind.value} cannot combine the requested {setting} with {other}",
        setting=setting,
        value=value,
        other=other,
    )
