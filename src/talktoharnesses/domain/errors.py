"""Domain error type with stable error codes (re-exported from tth-types)."""

from __future__ import annotations

from typing import TypeGuard

from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError as DomainError
from tth_types.public_messages import public_message as public_message

# What starting a session, or a write beside it, fails with when the harness
# was not asked and nothing was decided: its sandbox is not ready, the lease
# or the conversation's version moved, or no runtime slot is free. None of
# them rejects the session. The command worker leaves such a command claimed
# and delivers it again; recovery leaves the conversation as it is and tries
# again at its next pass (a stale owner hands the conversation over instead).
NOT_ATTEMPTED = frozenset(
    {
        ErrorCode.SANDBOX_PREPARING,
        ErrorCode.STALE_OWNER,
        ErrorCode.OPTIMISTIC_CONFLICT,
        ErrorCode.WORKER_LEASE_UNAVAILABLE,
        ErrorCode.CONVERSATION_BUSY,
    }
)


def not_attempted(error: BaseException) -> bool:
    """Whether ``error`` says only that a session start was not attempted
    (see :data:`NOT_ATTEMPTED`)."""
    return isinstance(error, DomainError) and error.code in NOT_ATTEMPTED


# What a split refuses a turn or an interaction answer with before its harness
# is asked: the session cannot take it now (no pending interaction, a turn
# already running), the harness cannot run the turn's model, or the split holds
# a different request under the same id. Every other failure of a delivery,
# including a split's own internal error, may come after the harness got the
# request, so its outcome is unknown. (For a session start, CONVERSATION_BUSY
# is in NOT_ATTEMPTED instead: no runtime slot is free, and the start is tried
# again.)
DELIVERY_REFUSALS = frozenset(
    {
        ErrorCode.INVALID_STATE,
        ErrorCode.CONVERSATION_BUSY,
        ErrorCode.PROVIDER_INCOMPATIBLE,
        ErrorCode.IDEMPOTENCY_CONFLICT,
    }
)


def delivery_refused(error: BaseException) -> TypeGuard[DomainError]:
    """Whether a turn's or answer's delivery failed because the harness was
    never asked (see :data:`DELIVERY_REFUSALS`)."""
    return isinstance(error, DomainError) and error.code in DELIVERY_REFUSALS


class SandboxReplacementDeferred(DomainError):
    """A preparation found the sandbox out of date while its split holds sessions.

    Nothing was replaced: the turns running there keep running, and no new
    session starts in the outdated sandbox. Retryable like every
    SANDBOX_PREPARING; the preparation that finds the split without sessions
    replaces the sandbox. The runtime manager closes its idle sessions there
    when a session start meets it, so only turns in flight hold the
    replacement up.
    """

    def __init__(self, kind: HarnessKind, name: str, *, part: str, sessions: int) -> None:
        super().__init__(
            ErrorCode.SANDBOX_PREPARING,
            f"sandbox {name} still runs {sessions} split session(s); "
            f"its {part} is replaced once they end",
            details={"kind": kind.value, "reason": "replacement_deferred", "sessions": sessions},
        )
