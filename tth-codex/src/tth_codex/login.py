"""Sign in to Codex with its own CLI, for TalkToHarnesses (ADR 0010).

Run in a login container as ``python -m tth_codex.login``; the command line is
:func:`tth_codex.shared.login_cli.main`.
"""

from __future__ import annotations

import sys

from tth_codex.shared.login_cli import Reading, code_line, link, main

# Plain ``codex login`` waits for a redirect to a port inside the container.
LOGIN = ("login", "--device-auth")
LOGOUT: tuple[str, ...] | None = ("logout",)
ENVIRONMENT: dict[str, str] = {}
# OpenAI's page refuses the code of an account without the setting, and the
# CLI prints nothing about it: it waits until the code expires.
DEVICE_CODE_NOTE = (
    "OpenAI accepts this code only if device code sign-in for Codex is turned "
    "on for the account: in ChatGPT's security settings, or for a workspace "
    "account by an admin in the workspace's permissions. After turning it on, "
    "start the sign-in again to get a new code."
)


def executable() -> str:
    """The CLI the Codex SDK runs, which is not on ``PATH``."""
    import codex_cli_bin

    return str(codex_cli_bin.bundled_codex_path())


def read(text: str) -> Reading:
    """Codex prints a fixed link, then a one-time code on a line of its own."""
    url = link(text, "Open this link")
    code = code_line(text, "one-time code")
    if url is None or code is None:
        return Reading()
    return Reading(
        interaction={"type": "device_code", "url": url, "code": code, "note": DEVICE_CODE_NOTE}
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
