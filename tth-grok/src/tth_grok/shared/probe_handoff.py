"""The probe a session start hands from the probe endpoint to its session create.

A session start probes its configuration twice within moments: the proxy asks
the split for a probe (``POST /v1/probe``) and records the launch it returns,
then creates the session (``POST /v1/sessions``), whose adapter must be probed
before it starts. Every probe launches the harness. The probe endpoint keeps
what it probed under the ``probe_id`` it returns (``ProbeResponse``); a
session create that names it (``CreateSessionRequest.probe_id``) goes on with
that instead of probing again. What is kept is handed over once and only for
``PROBE_HANDOFF_SECONDS``: a create naming no probe, or one unknown, taken or
expired, probes as before.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Generic, TypeVar
from uuid import UUID, uuid4

# How long a probe waits for its session create. It has to span what the
# proxy does between the two (recording the launch, the workspace's setup
# script); a probe no create follows (readiness, model discovery) is dropped.
PROBE_HANDOFF_SECONDS = 60.0

_Probed = TypeVar("_Probed")


class ProbeHandoff(Generic[_Probed]):
    """What the probe endpoint probed, by probe id, until a session create takes it."""

    def __init__(
        self,
        *,
        max_age: float = PROBE_HANDOFF_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_age = max_age
        self._clock = clock
        self._kept: dict[UUID, tuple[float, _Probed]] = {}

    def keep(self, probed: _Probed) -> UUID:
        """Keep ``probed`` for a session create; returns the probe id that names it."""
        now = self._clock()
        # Dropping what expired keeps the probes no create followed from piling up.
        self._kept = {
            probe_id: kept for probe_id, kept in self._kept.items() if now - kept[0] < self._max_age
        }
        probe_id = uuid4()
        self._kept[probe_id] = (now, probed)
        return probe_id

    def take(self, probe_id: UUID | None) -> _Probed | None:
        """What ``probe_id`` names, once; None when it names nothing kept, or expired."""
        kept = self._kept.pop(probe_id, None) if probe_id is not None else None
        if kept is None or self._clock() - kept[0] >= self._max_age:
            return None
        return kept[1]
