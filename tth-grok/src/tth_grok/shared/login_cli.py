"""Command line of a split's ``login`` module (ADR 0010).

TalkToHarnesses runs it in a login container made from the split's image,
never in the split service; without sandboxes, the ``talktoharnesses_login``
command runs it in the user's terminal. ``login`` is the split's ``login``
module:

``python -m <login>``
    Replace this process with the CLI's login command, on the container's
    terminal.
``python -m <login> logout``
    The same for the CLI's logout command; exit status 3 when it has none.
``python -m <login> parse <base64>``
    Print what the login command's output so far asks of the user, as JSON.
    The output arrives as plain text with escape sequences removed.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

__all__ = ["NO_LOGOUT_STATUS", "Reading", "code_line", "link", "main"]

NO_LOGOUT_STATUS = 3
_USAGE_STATUS = 2

_LINK = re.compile(r"https://[^\s\"'<>\x00-\x1f\x7f]+")
_CODE_LINE = re.compile(r"^[ \t]*([A-Z0-9]{3,8}(?:-[A-Z0-9]{3,8}){1,3})[ \t]*$", re.MULTILINE)


@dataclass(frozen=True)
class Reading:
    """What a login command's output asks of the user."""

    # A ``browser``, ``device_code`` or ``credentials`` interaction
    # (``tth_types.logins``), once the output shows all of it.
    interaction: Mapping[str, object] | None = None
    # Keystrokes TalkToHarnesses types for the user, at most once per sign-in.
    input: str | None = None
    # The command draws a full-screen interface: show the terminal itself.
    terminal: bool = False


def link(text: str, after: str) -> str | None:
    """The first https link that follows ``after`` in ``text``.

    ``None`` until something follows the link: one at the very end of the
    output may still be arriving.
    """
    start = text.find(after)
    if start < 0:
        return None
    match = _LINK.search(text, start + len(after))
    if match is None or match.end() == len(text):
        return None
    return match.group()


def code_line(text: str, after: str) -> str | None:
    """A one-time code on a line of its own that follows ``after`` in ``text``.

    ``None`` until the code's line has ended.
    """
    start = text.find(after)
    if start < 0:
        return None
    match = _CODE_LINE.search(text, start + len(after))
    if match is None or match.end() == len(text):
        return None
    return match.group(1)


def main(
    argv: Sequence[str],
    *,
    executable: Callable[[], str],
    login: Sequence[str],
    logout: Sequence[str] | None,
    environment: Mapping[str, str],
    read: Callable[[str], Reading],
) -> int:
    """Run one action of a ``login`` module; returns only when nothing was executed."""
    action = argv[0] if argv else "login"
    if action == "parse" and len(argv) == 2:
        try:
            text = base64.b64decode(argv[1], validate=True).decode("utf-8", "replace")
        except (binascii.Error, ValueError):
            print("parse takes base64 text", file=sys.stderr)
            return _USAGE_STATUS
        reading = read(text)
        json.dump(
            {
                "interaction": reading.interaction,
                "input": reading.input,
                "terminal": reading.terminal,
            },
            sys.stdout,
        )
        return 0
    if action in ("login", "logout") and len(argv) <= 1:
        arguments = login if action == "login" else logout
        if arguments is None:
            return NO_LOGOUT_STATUS
        path = executable()
        command = [path, *arguments]
        merged = {**os.environ, **environment}
        if sys.platform == "win32":
            # Windows would start the CLI beside this process, whose parent
            # then sees it end at once.
            return subprocess.run(command, env=merged, check=False).returncode
        os.execve(path, command, merged)
    print("usage: [login | logout | parse <base64 text>]", file=sys.stderr)
    return _USAGE_STATUS
