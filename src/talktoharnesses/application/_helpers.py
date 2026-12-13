"""Internal helpers shared across application command and recovery executors."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import TypedDict

from talktoharnesses.application.faults import FaultCallback, FaultPoint, checkpoint
from talktoharnesses.application.observability import get_observability
from talktoharnesses.application.publisher import CommittedEventPublisher
from talktoharnesses.domain.enums import ErrorCode
from talktoharnesses.domain.errors import DomainError, public_message
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import Command
from talktoharnesses.domain.transitions import ConversationState

logger = logging.getLogger(__name__)


class FenceCommitKwargs(TypedDict, total=False):
    """Typed keyword arguments forwarding a conversation's worker fence to persistence."""

    worker_id: str
    fence: int


def settle_command(command: Command, *, now: datetime) -> Command:
    """Mark a command delivered (if not already) and settled at ``now``."""
    delivered = command if command.delivered_at is not None else command.mark_delivered(now)
    return delivered.settle(now)


def public_failure_message(exc: BaseException, default_code: ErrorCode) -> str:
    """Render the client-safe failure message for an executor exception."""
    return public_message(
        exc.code if isinstance(exc, DomainError) else default_code,
        details=exc.details if isinstance(exc, DomainError) else None,
    )


async def safe_publish(
    publisher: CommittedEventPublisher,
    events: Sequence[ConversationEvent],
    *,
    state: ConversationState | None = None,
    fault_callback: FaultCallback = None,
    context: str = "commit",
) -> None:
    """Observe and publish committed events without turning publisher faults into commit errors."""
    if not events:
        return
    get_observability().observe_committed_events(events, state=state)
    try:
        await publisher.publish(events)
        if fault_callback is not None:
            await checkpoint(fault_callback, FaultPoint.AFTER_PUBLICATION)
    except Exception:
        logger.exception("publisher failed after %s; events remain durable", context)
