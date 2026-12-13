"""One conversation's live runtime, as the runtime manager holds it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from typing import Protocol
from uuid import UUID

from talktoharnesses.application.persistence_types import WorkerFence
from talktoharnesses.domain.models import LaunchSnapshot, ProcessRecord
from talktoharnesses.providers.adapter import HarnessAdapter, HarnessSession
from talktoharnesses.runtime.events import ProcessEvent


def _empty_tasks() -> list[asyncio.Task[None]]:
    return []


def _empty_task_set() -> set[asyncio.Task[None]]:
    return set()


class RuntimePhase(Enum):
    """Explicit lifecycle phase for one live conversation runtime."""

    ACTIVE = "active"
    CLOSING = "closing"
    CLOSED = "closed"


class SessionCloseAction(StrEnum):
    CLOSE = "close"
    REAP = "reap"


class TeardownDisposition(Enum):
    """Closed set of valid teardown instructions (eliminates invalid boolean states)."""

    AFTER_CLOSE = (False, True)
    DETACH_SPLIT = (False, False)
    FORCE_ABORT = (True, True)

    @property
    def close_adapter(self) -> bool:
        return self.value[0]

    @property
    def terminate_process(self) -> bool:
        return self.value[1]


TEARDOWN_AFTER_CLOSE = TeardownDisposition.AFTER_CLOSE
TEARDOWN_DETACH_SPLIT = TeardownDisposition.DETACH_SPLIT
TEARDOWN_FORCE_ABORT = TeardownDisposition.FORCE_ABORT


class SupervisedProcess(Protocol):
    """Surface RuntimeManager reads from a supervised process.

    Satisfied by the local ``ProcessHandle`` and by ``RemoteProcessHandle``
    (a mirror of a split-service-supervised process).
    """

    @property
    def pid(self) -> int | None: ...

    @property
    def returncode(self) -> int | None: ...

    @property
    def redacted_stderr_tail(self) -> str: ...

    @property
    def forced(self) -> bool: ...

    @property
    def forced_reason(self) -> str | None: ...

    @property
    def stderr_truncated(self) -> bool: ...

    @property
    def retained_stderr_bytes(self) -> int: ...

    def events(self) -> AsyncIterator[ProcessEvent]: ...

    async def close(self) -> None: ...

    async def force_terminate(self, *, reason: str | None = "forced") -> None: ...


@dataclass
class ManagedRuntime:
    conversation_id: UUID
    owner_id: str
    adapter: HarnessAdapter
    session: HarnessSession
    process: SupervisedProcess | None
    process_record: ProcessRecord
    launch: LaunchSnapshot
    lease: WorkerFence | None = None
    tasks: list[asyncio.Task[None]] = field(default_factory=_empty_tasks)
    # Reads of ended turns' model calls still asking the adapter; closing the
    # session waits for them a short while (they need the session), and
    # teardown leaves them be.
    model_call_reads: set[asyncio.Task[None]] = field(default_factory=_empty_task_set)
    phase: RuntimePhase = RuntimePhase.ACTIVE
    terminal_persisted: bool = False
    stderr_truncation_persisted: bool = False

    @property
    def closing(self) -> bool:
        return self.phase is RuntimePhase.CLOSING

    @property
    def closed(self) -> bool:
        return self.phase is RuntimePhase.CLOSED

    def begin_close(self) -> bool:
        """Transition ACTIVE -> CLOSING; returns False if already leaving."""
        if self.phase is not RuntimePhase.ACTIVE:
            return False
        self.phase = RuntimePhase.CLOSING
        return True

    def begin_force_close(self) -> bool:
        """Transition ACTIVE/CLOSING -> CLOSING; returns False only if already CLOSED."""
        if self.phase is RuntimePhase.CLOSED:
            return False
        self.phase = RuntimePhase.CLOSING
        return True

    def mark_closed(self) -> bool:
        """Transition any non-CLOSED phase -> CLOSED; returns False if already closed."""
        if self.phase is RuntimePhase.CLOSED:
            return False
        self.phase = RuntimePhase.CLOSED
        return True
