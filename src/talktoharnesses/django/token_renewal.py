"""Keep a client's token file valid for as long as the service runs.

``TTH_TOKEN_OUTPUT_FILE`` names a file a client reads its token from. Whatever
starts the service writes it once; a service that then runs for longer than
the token's lifetime would lock its own client out, so it also renews the file.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
from collections.abc import Mapping
from pathlib import Path

from asgiref.sync import sync_to_async
from django.core.management import CommandError, call_command
from django.db import DatabaseError

logger = logging.getLogger(__name__)

TOKEN_OUTPUT_FILE_ENV = "TTH_TOKEN_OUTPUT_FILE"
TOKEN_USERNAME_ENV = "TTH_TOKEN_USERNAME"
DEFAULT_TOKEN_USERNAME = "agentbahn"
CHECK_SECONDS = 6 * 3600.0


def renew_token_file(path: Path, username: str) -> None:
    """Blocking; replace the file's token when it is about to expire."""
    # The command prints when the token expires, never the token itself.
    call_command(
        "talktoharnesses_issue_token",
        username=username,
        output_file=path,
        stdout=io.StringIO(),
    )


async def keep_token_file_valid(path: Path, username: str) -> None:
    """Check the file now, as a restarted service may never run until the next
    check, then again and again; ends only by cancellation."""
    while True:
        try:
            await sync_to_async(renew_token_file)(path, username)
        except (CommandError, DatabaseError, OSError):
            logger.exception("the token file %s was not renewed; trying again later", path)
        await asyncio.sleep(CHECK_SECONDS)


def start_token_renewal(environ: Mapping[str, str] = os.environ) -> asyncio.Task[None] | None:
    """Renew the token file ``environ`` names in the background, if it names one."""
    raw = environ.get(TOKEN_OUTPUT_FILE_ENV, "").strip()
    if not raw:
        return None
    username = environ.get(TOKEN_USERNAME_ENV, "").strip() or DEFAULT_TOKEN_USERNAME
    return asyncio.create_task(keep_token_file_valid(Path(raw).expanduser(), username))
