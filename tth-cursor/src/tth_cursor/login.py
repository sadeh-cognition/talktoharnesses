"""Sign in to Cursor with its own CLI, for TalkToHarnesses (ADR 0010).

Run in a login container as ``python -m tth_cursor.login``; the command line is
:func:`tth_cursor.shared.login_cli.main`.
"""

from __future__ import annotations

import sys

from tth_types.enums import HarnessKind

from tth_cursor.shared.login_cli import Reading, link, main
from tth_cursor.shared.paths import resolve_kind_executable

LOGIN = ("login",)
LOGOUT: tuple[str, ...] | None = ("logout",)
# Without it the CLI tries to open a browser in the container first.
ENVIRONMENT = {"NO_OPEN_BROWSER": "1"}


def executable() -> str:
    return str(resolve_kind_executable(HarnessKind.CURSOR))


def read(text: str) -> Reading:
    """Cursor prints a link and watches for the sign-in by itself."""
    url = link(text, "navigate to this link:")
    if url is None:
        return Reading()
    return Reading(interaction={"type": "browser", "url": url})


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
