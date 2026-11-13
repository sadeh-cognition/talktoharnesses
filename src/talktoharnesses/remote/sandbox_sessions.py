"""What a sandbox's split says about itself, read without the proxy's client.

A preparation asks the split for its session count before it replaces any
part of an outdated sandbox: the harnesses of those sessions run there, so
replacing it would end their turns.
"""

from __future__ import annotations

import json
import logging
from typing import Any, cast

from tth_types.enums import HarnessKind

from talktoharnesses.domain.errors import SandboxReplacementDeferred

logger = logging.getLogger(__name__)

# The port every split image serves on inside its container.
SPLIT_PORT = 8010
# How a split's own session count is read from inside its container: the
# command of the split images' health check, bounded so a hung split cannot
# hold a preparation.
_HEALTH_COMMAND = ("curl", "-fsS", "--max-time", "3", f"http://127.0.0.1:{SPLIT_PORT}/v1/health")


def health_field(body: str | bytes, name: str) -> object:
    """One field of a ``/v1/health`` body, or None when it is unparseable.

    Read leniently: a split may report more than this proxy knows.
    """
    try:
        health: object = json.loads(body)
    except ValueError:
        return None
    if not isinstance(health, dict):
        return None
    return cast("dict[str, object]", health).get(name)


def split_sessions(container: Any, *, name: str) -> int:
    """Blocking; how many sessions the split in ``container`` holds, by its
    own count.

    Zero for a container that is not running, that Docker reports unhealthy,
    or whose split does not answer: nothing there can be reattached, so it is
    replaced like any other outdated container.
    """
    from docker.errors import DockerException

    if container.status != "running":
        return 0
    state = cast("dict[str, Any]", container.attrs.get("State") or {})
    if (state.get("Health") or {}).get("Status") == "unhealthy":
        return 0
    try:
        result = container.exec_run(list(_HEALTH_COMMAND), stderr=False)
    except DockerException as exc:
        logger.warning("sandbox %s could not be asked for its sessions: %s", name, exc)
        return 0
    if result.exit_code != 0:
        return 0
    sessions = health_field(result.output, "sessions")
    return sessions if isinstance(sessions, int) and not isinstance(sessions, bool) else 0


def require_no_sessions(container: Any, kind: HarnessKind, *, name: str, part: str) -> None:
    """Blocking; raises :class:`SandboxReplacementDeferred` while the split in
    ``container`` holds sessions, so replacing ``part`` of the sandbox would
    end their turns."""
    sessions = split_sessions(container, name=name)
    if sessions:
        logger.info(
            "sandbox %s keeps its outdated %s: its split still runs %d session(s)",
            name,
            part,
            sessions,
        )
        raise SandboxReplacementDeferred(kind, name, part=part, sessions=sessions)
