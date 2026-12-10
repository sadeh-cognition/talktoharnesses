"""Sign in to Muse Code with its own CLI, for TalkToHarnesses (ADR 0010).

Run in a login container as ``python -m tth_muse.login``; the command line is
:func:`tth_muse.shared.login_cli.main`.
"""

from __future__ import annotations

import sys

from tth_types.enums import HarnessKind

from tth_muse.shared.login_cli import Reading, code_line, link, main
from tth_muse.shared.paths import resolve_kind_executable

LOGIN = ("login",)
LOGOUT: tuple[str, ...] | None = ("logout",)
ENVIRONMENT: dict[str, str] = {}


def executable() -> str:
    return str(resolve_kind_executable(HarnessKind.MUSE))


def read(text: str) -> Reading:
    """Muse prints a link and a code, then waits for Enter before it starts
    watching for the approval; no browser can open in the container."""
    proceed = "\r" if "Press Enter to open it" in text else None
    url = link(text, "Open this page")
    code = code_line(text, "confirm this code")
    if url is None or code is None:
        return Reading()
    return Reading(interaction={"type": "device_code", "url": url, "code": code}, input=proceed)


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
