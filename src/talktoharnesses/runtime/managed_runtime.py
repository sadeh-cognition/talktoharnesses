"""One conversation's live runtime, as the runtime manager holds it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID

from talktoharnesses.domain.models import LaunchSnapshot, ProcessRecord
from talktoharnesses.providers.adapter import HarnessAdapter, HarnessSession
from talktoharnesses.runtime.events import ProcessEvent


def _empty_tasks() -> list[asyncio.Task[None]]:
    return []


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
    worker_id: str | None = None
    fence: int | None = None
    tasks: list[asyncio.Task[None]] = field(default_factory=_empty_tasks)
    closing: bool = False
    closed: bool = False
    terminal_persisted: bool = False
    stderr_truncation_persisted: bool = False
    # The conversation's ``updated_at`` as the manager's latest process-event
    # commit left it, with the time of the last activity before that commit:
    # the idle reap looks past the manager's own process events.
    process_event_stamp: tuple[datetime, datetime] | None = None
