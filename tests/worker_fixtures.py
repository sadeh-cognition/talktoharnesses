"""Readiness setup for tests that drive the command worker themselves."""

from __future__ import annotations

from unittest.mock import Mock

from talktoharnesses.application.command_processor import _ProcessorRunning
from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.application.worker_coordinator import WorkerPhase, _WorkerLifecycle


def mark_worker_ready(service: TalkToHarnessesService) -> None:
    """Report the command worker ready without starting it.

    The service refuses new commands until its worker is ready for work; tests
    that never call ``start`` use this so it accepts them.
    """
    service.coordinator._lifecycle = _WorkerLifecycle(
        phase=WorkerPhase.RUNNING,
        initial_recovery_complete=True,
        draining=False,
        lease_healthy=True,
        heartbeat_healthy=True,
    )
    service.processor._state = _ProcessorRunning(claims_enabled=True)
    service.processor._claim_task = Mock(done=Mock(return_value=False))
