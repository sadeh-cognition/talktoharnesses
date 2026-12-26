"""Issue the API token of a service user, keeping one that still works.

Deployment scripts run this on every start, so it is idempotent: a current
token that authenticates for the user and stays valid long enough is reused,
and only otherwise is a new one issued (which invalidates the user's previous
token; see :func:`talktoharnesses.django.auth.issue_token_sync`).

A current token that was replaced since, through the rotation API or the
admin, is not reissued while its replacement is valid: the client holding the
replacement keeps working, and the command reports ``"replaced": true``
without a token. Only the token the client reads counts as current for that:
the ``--output-file`` one when that option is given (so an empty or missing
file always gets a token), else the ``--current-token-file`` or variable one.
A token that still authenticates for the user is never treated as replaced.
``--force`` issues one anyway.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from talktoharnesses.django.token_renewal import (
    DEFAULT_MIN_VALID_DAYS,
    DEFAULT_TOKEN_USERNAME,
    ensure_token_valid,
    read_token_file,
    write_token_file,
)
from talktoharnesses.domain.errors import DomainError

__all__ = ["DEFAULT_MIN_VALID_DAYS", "DEFAULT_USERNAME", "TOKEN_ENV", "Command", "write_token_file"]

TOKEN_ENV = "TALKTOHARNESSES_API_TOKEN"
DEFAULT_USERNAME = DEFAULT_TOKEN_USERNAME


class Command(BaseCommand):
    help = (
        "Print (or write) an API token for a service user, creating the user if needed. "
        "A current token that still authenticates and stays valid for --min-valid-days is "
        "reused. One that was rotated or reissued elsewhere since is left alone while its "
        "replacement is valid. Otherwise a new one is issued, which invalidates the user's "
        "previous token."
    )

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--username",
            default=DEFAULT_USERNAME,
            help=f"Service user to issue the token for (default {DEFAULT_USERNAME!r}).",
        )
        parser.add_argument(
            "--current-token-file",
            type=Path,
            help=f"File holding the current token; defaults to the {TOKEN_ENV} variable.",
        )
        parser.add_argument(
            "--output-file",
            type=Path,
            help=(
                "Write only the bare token to this file (mode 0600, replaced atomically) and "
                "leave it out of the printed JSON. A reusable token already in the file is kept."
            ),
        )
        parser.add_argument(
            "--min-valid-days",
            type=float,
            default=DEFAULT_MIN_VALID_DAYS,
            help="Reissue when the current token expires sooner than this (default 7).",
        )
        parser.add_argument(
            "--allow-provider-logins",
            action="store_true",
            help=(
                "Also give the user the permission to sign harness kinds in to and out of "
                "their providers through the API. Without the option the user's permissions "
                "stay as they are."
            ),
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Always issue a new token, invalidating the current one.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        username: str = options["username"]
        output_file: Path | None = options.get("output_file")
        current_file: Path | None = options.get("current_token_file")
        min_valid = timedelta(days=options["min_valid_days"])
        try:
            current = (
                read_token_file(current_file)
                if current_file is not None
                else os.environ.get(TOKEN_ENV)
            )
            outcome = ensure_token_valid(
                username=username,
                output_file=output_file,
                current_token=current,
                min_valid=min_valid,
                allow_provider_logins=bool(options.get("allow_provider_logins")),
                force=bool(options["force"]),
            )
        except OSError as exc:
            raise CommandError(f"cannot access token file: {exc}") from exc
        except DomainError as exc:
            raise CommandError(exc.message) from exc

        for warning in outcome.warnings:
            self.stderr.write(warning)

        if outcome.replaced:
            self.stdout.write(
                json.dumps(
                    {
                        "username": outcome.username,
                        "expires_at": outcome.expires_at.astimezone(UTC).isoformat(
                            timespec="seconds"
                        ),
                        "reused": False,
                        "replaced": True,
                    }
                )
            )
            return

        result: dict[str, object] = {
            "username": outcome.username,
            "expires_at": outcome.expires_at.astimezone(UTC).isoformat(timespec="seconds"),
            "reused": outcome.reused,
        }
        if output_file is None:
            # Container logs keep stdout; the secret stays in the file when --output-file is set.
            result["token"] = outcome.token
        self.stdout.write(json.dumps(result))
