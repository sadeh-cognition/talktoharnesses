"""Sign in to Prime Agent with its own CLI, for TalkToHarnesses (ADR 0010).

Run in a login container as ``python -m tth_prime_agent.login``; the command line is
:func:`tth_prime_agent.shared.login_cli.main`.
"""

from __future__ import annotations

import sys

from tth_types.enums import HarnessKind

from tth_prime_agent.shared.login_cli import Reading, main
from tth_prime_agent.shared.paths import resolve_kind_executable

# Prime Agent signs in from ``/login`` inside its own interface.
LOGIN: tuple[str, ...] = ()
LOGOUT: tuple[str, ...] | None = None
ENVIRONMENT: dict[str, str] = {}


def executable() -> str:
    return str(resolve_kind_executable(HarnessKind.PRIME_AGENT))


def read(text: str) -> Reading:
    """Once the interface has drawn, open its sign-in screen for the user."""
    if not text.strip():
        return Reading()
    return Reading(terminal=True, input="/login\r")


if __name__ == "__main__":
    sys.exit(
        main(
            sys.argv[1:],
            executable=executable,
            login=LOGIN,
            logout=LOGOUT,
            environment=ENVIRONMENT,
            read=read,
        )
    )
