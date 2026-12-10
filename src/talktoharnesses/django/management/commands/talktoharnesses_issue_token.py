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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from talktoharnesses.application.provider_logins import MANAGE_PROVIDER_LOGINS
from talktoharnesses.django.auth import (
    AuthenticationFailed,
    authenticate_token_sync,
    issue_token_sync,
    replacement_expiry_sync,
    validate_jwt_settings,
)
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.gateway.credentials import atomic_write_text

TOKEN_ENV = "TALKTOHARNESSES_API_TOKEN"
DEFAULT_USERNAME = "agentbahn"
DEFAULT_MIN_VALID_DAYS = 7.0


def _service_user(username: str) -> Any:
    """The active user ``username``, created without a usable password if missing."""
    user_model: Any = get_user_model()
    user, created = user_model.objects.get_or_create(**{user_model.USERNAME_FIELD: username})
    if created:
        user.set_unusable_password()
        user.save()
    if not user.is_active:
        raise CommandError(f"user {username!r} is inactive; activate it or choose another user")
    return user


def _allow_provider_logins(user: Any) -> None:
    """Let ``user`` sign harness kinds in to and out of their providers."""
    from django.contrib.auth.models import Permission

    app_label, codename = MANAGE_PROVIDER_LOGINS.split(".")
    try:
        permission = Permission.objects.get(content_type__app_label=app_label, codename=codename)
    except Permission.DoesNotExist as exc:
        raise CommandError(
            f"the {MANAGE_PROVIDER_LOGINS} permission does not exist; run migrate first"
        ) from exc
    user.user_permissions.add(permission)


def _read_token(path: Path) -> str | None:
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CommandError(f"cannot read token file {path}: {exc}") from exc
    return token or None


def _token_expiry(token: str, user: Any) -> datetime | None:
    """When ``token`` expires, if it currently authenticates as ``user``."""
    try:
        owner, expires_at = authenticate_token_sync(token)
    except AuthenticationFailed:
        return None
    return expires_at if owner.pk == user.pk else None


def write_token_file(path: Path, token: str) -> None:
    """Atomically replace ``path`` with the bare token, readable by its owner only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, token)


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
            ttl = validate_jwt_settings().token_ttl
        except DomainError as exc:
            raise CommandError(exc.message) from exc
        if ttl < min_valid:
            self.stderr.write(
                f"warning: the token lifetime ({ttl}) is shorter than --min-valid-days "
                f"({min_valid}); every run issues a new token"
            )

        user = _service_user(username)
        if options.get("allow_provider_logins"):
            _allow_provider_logins(user)
        current = _read_token(current_file) if current_file else os.environ.get(TOKEN_ENV)
        written = _read_token(output_file) if output_file else None
        token: str | None = None
        expires_at: datetime | None = None
        candidates = list(dict.fromkeys(item.strip() for item in (current, written) if item))
        if not options["force"]:
            deadline = datetime.now(UTC) + min_valid
            expiries = {candidate: _token_expiry(candidate, user) for candidate in candidates}
            for candidate, expiry in expiries.items():
                if expiry is not None and expiry >= deadline:
                    token, expires_at = candidate, expiry
                    break
            # The user's current token, merely close to expiry, is renewed; only a
            # stale token held by the client is left alone for its replacement.
            held = written if output_file is not None else current
            if token is None and held and all(expiry is None for expiry in expiries.values()):
                replaced = self._replacement(held.strip(), user)
                if replaced is not None:
                    self.stdout.write(
                        json.dumps(
                            {
                                "username": username,
                                "expires_at": replaced.astimezone(UTC).isoformat(
                                    timespec="seconds"
                                ),
                                "reused": False,
                                "replaced": True,
                            }
                        )
                    )
                    return
        reused = token is not None
        if token is None or expires_at is None:
            try:
                issued = issue_token_sync(user)
            except DomainError as exc:
                raise CommandError(f"could not issue a token for {username!r}: {exc}") from exc
            token, expires_at = issued.token, issued.expires_at

        result: dict[str, object] = {
            "username": username,
            "token": token,
            "expires_at": expires_at.astimezone(UTC).isoformat(timespec="seconds"),
            "reused": reused,
        }
        if output_file is not None:
            if written != token:
                write_token_file(output_file, token)
            # Container logs keep stdout; the secret stays in the file.
            del result["token"]
        self.stdout.write(json.dumps(result))

    def _replacement(self, held: str, user: Any) -> datetime | None:
        """The expiry of the valid token that replaced ``held``, warned about."""
        expiry = replacement_expiry_sync(held, user)
        if expiry is None or expiry <= datetime.now(UTC):
            return None
        self.stderr.write(
            f"warning: the current token of {user.get_username()!r} was replaced "
            "(rotated through the API or issued elsewhere) by one valid until "
            f"{expiry.astimezone(UTC).isoformat(timespec='seconds')}; keeping that "
            "one, so the token file or variable is stale. Use --force to issue a new "
            "token, which invalidates the replacement."
        )
        return expiry
