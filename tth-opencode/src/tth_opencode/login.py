"""Sign in to OpenCode with its own CLI, for TalkToHarnesses (ADR 0010).

Run in a login container as ``python -m tth_opencode.login``; the command line is
:func:`tth_opencode.shared.login_cli.main`.
"""

from __future__ import annotations

import sys

from tth_types.enums import HarnessKind

from tth_opencode.shared.login_cli import Reading, main
from tth_opencode.shared.paths import resolve_kind_executable

LOGIN = ("auth", "login")
# ``opencode auth logout`` asks which provider in a picker; removing its login
# file signs out of all of them.
LOGOUT: tuple[str, ...] | None = None
ENVIRONMENT: dict[str, str] = {}


def executable() -> str:
    return str(resolve_kind_executable(HarnessKind.OPENCODE))


def read(text: str) -> Reading:
    """OpenCode asks for a provider and a method in pickers of its own."""
    del text
    return Reading(terminal=True)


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
