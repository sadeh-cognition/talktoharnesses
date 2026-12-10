"""Sign in to Antigravity with its own CLI, for TalkToHarnesses (ADR 0010).

Run in a login container as ``python -m tth_antigravity.login``; the command line is
:func:`tth_antigravity.shared.login_cli.main`.
"""

from __future__ import annotations

import sys

from tth_types.enums import HarnessKind

from tth_antigravity.shared.login_cli import Reading, link, main
from tth_antigravity.shared.paths import resolve_kind_executable

LOGIN = ("acp", "--login")
# agy has no logout command; removing its login file signs it out.
LOGOUT: tuple[str, ...] | None = None
ENVIRONMENT: dict[str, str] = {}


def executable() -> str:
    return str(resolve_kind_executable(HarnessKind.ANTIGRAVITY))


def read(text: str) -> Reading:
    """agy prints a Google link, then asks for the code or the page it lands on."""
    url = link(text, "log in with Google:")
    if url is None or "paste the authorization code" not in text:
        return Reading()
    return Reading(
        interaction={
            "type": "credentials",
            "url": url,
            "fields": [
                {
                    "name": "code",
                    "label": "Authorization code, or the address of the page you land on",
                    "secret": True,
                }
            ],
        }
    )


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
