"""Sign in to Grok with its own CLI, for TalkToHarnesses (ADR 0010).

Run in a login container as ``python -m tth_grok.login``; the command line is
:func:`tth_grok.shared.login_cli.main`.
"""

from __future__ import annotations

import sys

from tth_types.enums import HarnessKind

from tth_grok.shared.login_cli import Reading, code_line, link, main
from tth_grok.shared.paths import resolve_kind_executable

# Plain ``grok login`` waits for a redirect to a port inside the container.
LOGIN = ("login", "--device-auth")
LOGOUT: tuple[str, ...] | None = ("logout",)
ENVIRONMENT: dict[str, str] = {}


def executable() -> str:
    return str(resolve_kind_executable(HarnessKind.GROK))


def read(text: str) -> Reading:
    """Grok prints a link that carries the code, then the code to confirm."""
    url = link(text, "open this URL")
    code = code_line(text, "Confirm this code")
    if url is None or code is None:
        return Reading()
    return Reading(interaction={"type": "device_code", "url": url, "code": code})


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
