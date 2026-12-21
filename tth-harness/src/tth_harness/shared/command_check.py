"""Ask the proxy's project command guard whether a shell command may run.

The sandbox gateway answers ``POST /__tth/command-check`` at the URL in
``TTH_COMMAND_CHECK_URL``. Every failure to get a clear allow is a deny, and
the whole check is bounded by one deadline, so a caller whose own runner has
a timeout (Grok kills a slow hook and then runs the call) gets the deny in time.
"""

from __future__ import annotations

import http.client
import json
import os
import threading
import urllib.request

COMMAND_CHECK_URL_ENV = "TTH_COMMAND_CHECK_URL"

# The whole check, connect and reply together.
CHECK_DEADLINE_SECONDS = 8.0


def command_check_url() -> str | None:
    return os.environ.get(COMMAND_CHECK_URL_ENV) or None


def command_allowed(command: str, cwd: str, *, deadline: float = CHECK_DEADLINE_SECONDS) -> bool:
    """The guard's decision for ``command``; False when it cannot be asked in time."""
    url = command_check_url()
    if url is None:
        return False
    decisions: list[bool] = []
    # urllib's timeout bounds each socket operation, not the request, so the
    # request runs on a thread the deadline abandons.
    worker = threading.Thread(
        target=lambda: decisions.append(_ask(url, command, cwd, deadline)), daemon=True
    )
    worker.start()
    worker.join(deadline)
    return decisions == [True]


def _ask(url: str, command: str, cwd: str, timeout: float) -> bool:
    request = urllib.request.Request(
        url,
        data=json.dumps({"command": command, "cwd": cwd}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            decision = json.load(response)
    # A reply cut short raises http.client's errors, which are not OSErrors.
    except (OSError, ValueError, http.client.HTTPException):
        return False
    return isinstance(decision, dict) and decision.get("allowed") is True
