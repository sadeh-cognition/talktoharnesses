"""Sign in to Claude Code with its own CLI, for TalkToHarnesses (ADR 0010).

Run in a login container as ``python -m tth_claude.login``; the command line is
:func:`tth_claude.shared.login_cli.main`.
"""

from __future__ import annotations

import sys
from pathlib import Path

from tth_claude.shared.login_cli import Reading, link, main

# ``claude setup-token`` prints nothing without a terminal of its own size.
LOGIN = ("auth", "login")
LOGOUT: tuple[str, ...] | None = ("auth", "logout")
ENVIRONMENT: dict[str, str] = {}


def executable() -> str:
    """The CLI bundled with the Claude Agent SDK, which is not on ``PATH``."""
    import claude_agent_sdk

    name = "claude.exe" if sys.platform == "win32" else "claude"
    return str(Path(claude_agent_sdk.__file__).resolve().parent / "_bundled" / name)


def read(text: str) -> Reading:
    """Claude Code prints a link, then asks for the code its page shows."""
    url = link(text, "visit:")
    if url is None or "Paste code here" not in text:
        return Reading()
    return Reading(
        interaction={
            "type": "credentials",
            "url": url,
            "fields": [{"name": "code", "label": "Authentication code", "secret": True}],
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
