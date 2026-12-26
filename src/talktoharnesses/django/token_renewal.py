"""Keep a client's token file valid for as long as the service runs.

``TTH_TOKEN_OUTPUT_FILE`` names a file a client reads its token from. Whatever
starts the service writes it once; a service that then runs for longer than
the token's lifetime would lock its own client out, so it also renews the file.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.db import DatabaseError

from talktoharnesses.application.provider_logins import MANAGE_PROVIDER_LOGINS
from talktoharnesses.django.auth import (
    AuthenticationFailed,
    authenticate_token_sync,
    issue_token_sync,
    replacement_expiry_sync,
    validate_jwt_settings,
)
from talktoharnesses.domain.enums import ErrorCode
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.gateway.credentials import atomic_write_text

logger = logging.getLogger(__name__)

TOKEN_OUTPUT_FILE_ENV = "TTH_TOKEN_OUTPUT_FILE"
TOKEN_USERNAME_ENV = "TTH_TOKEN_USERNAME"
DEFAULT_TOKEN_USERNAME = "agentbahn"
DEFAULT_MIN_VALID_DAYS = 7.0
CHECK_SECONDS = 6 * 3600.0


@dataclass(frozen=True, slots=True)
class TokenRenewalOutcome:
    """Result of an idempotent service-user token check or issuance."""

    username: str
    expires_at: datetime
    reused: bool
    replaced: bool = False
    token: str | None = None
    warnings: tuple[str, ...] = ()


def write_token_file(path: Path, token: str) -> None:
    """Atomically replace ``path`` with the bare token, readable by its owner only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, token)


def _service_user(username: str) -> Any:
    """The active user ``username``, created without a usable password if missing."""
    user_model: Any = get_user_model()
    user, created = user_model.objects.get_or_create(**{user_model.USERNAME_FIELD: username})
    if created:
        user.set_unusable_password()
        user.save()
    if not user.is_active:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"user {username!r} is inactive; activate it or choose another user",
        )
    return user


def _allow_provider_logins(user: Any) -> None:
    """Let ``user`` sign harness kinds in to and out of their providers."""
    from django.contrib.auth.models import Permission

    app_label, codename = MANAGE_PROVIDER_LOGINS.split(".")
    try:
        permission = Permission.objects.get(content_type__app_label=app_label, codename=codename)
    except Permission.DoesNotExist as exc:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"the {MANAGE_PROVIDER_LOGINS} permission does not exist; run migrate first",
        ) from exc
    user.user_permissions.add(permission)


def read_token_file(path: Path) -> str | None:
    """Read a bare token from ``path``; ``None`` when missing or empty."""
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return token or None


def _token_expiry(token: str, user: Any) -> datetime | None:
    """When ``token`` expires, if it currently authenticates as ``user``."""
    try:
        owner, expires_at = authenticate_token_sync(token)
    except AuthenticationFailed:
        return None
    return expires_at if owner.pk == user.pk else None


def ensure_token_valid(
    *,
    username: str = DEFAULT_TOKEN_USERNAME,
    output_file: Path | None = None,
    current_token: str | None = None,
    min_valid: timedelta = timedelta(days=DEFAULT_MIN_VALID_DAYS),
    allow_provider_logins: bool = False,
    force: bool = False,
) -> TokenRenewalOutcome:
    """Blocking; keep a valid service-user token or issue a new one.

    Never inspects process environment variables: callers supply ``current_token``
    explicitly when checking a token outside ``output_file``.
    """
    warnings: list[str] = []
    ttl = validate_jwt_settings().token_ttl
    if ttl < min_valid:
        warnings.append(
            f"warning: the token lifetime ({ttl}) is shorter than --min-valid-days "
            f"({min_valid}); every run issues a new token"
        )

    user = _service_user(username)
    if allow_provider_logins:
        _allow_provider_logins(user)
    written = read_token_file(output_file) if output_file is not None else None
    token: str | None = None
    expires_at: datetime | None = None
    candidates = list(dict.fromkeys(item.strip() for item in (current_token, written) if item))
    if not force:
        deadline = datetime.now(UTC) + min_valid
        expiries = {candidate: _token_expiry(candidate, user) for candidate in candidates}
        for candidate, expiry in expiries.items():
            if expiry is not None and expiry >= deadline:
                token, expires_at = candidate, expiry
                break
        # The user's current token, merely close to expiry, is renewed; only a
        # stale token held by the client is left alone for its replacement.
        held = written if output_file is not None else current_token
        if token is None and held and all(expiry is None for expiry in expiries.values()):
            expiry = replacement_expiry_sync(held.strip(), user)
            if expiry is not None and expiry > datetime.now(UTC):
                warnings.append(
                    f"warning: the current token of {user.get_username()!r} was replaced "
                    "(rotated through the API or issued elsewhere) by one valid until "
                    f"{expiry.astimezone(UTC).isoformat(timespec='seconds')}; keeping that "
                    "one, so the token file or variable is stale. Use --force to issue a new "
                    "token, which invalidates the replacement."
                )
                return TokenRenewalOutcome(
                    username=username,
                    expires_at=expiry,
                    reused=False,
                    replaced=True,
                    token=None,
                    warnings=tuple(warnings),
                )

    reused = token is not None
    if token is None or expires_at is None:
        issued = issue_token_sync(user)
        token, expires_at = issued.token, issued.expires_at

    if output_file is not None and written != token:
        write_token_file(output_file, token)

    return TokenRenewalOutcome(
        username=username,
        expires_at=expires_at,
        reused=reused,
        replaced=False,
        token=token,
        warnings=tuple(warnings),
    )


def renew_token_file(path: Path, username: str) -> TokenRenewalOutcome:
    """Blocking; replace the file's token when it is about to expire."""
    outcome = ensure_token_valid(username=username, output_file=path)
    for warning in outcome.warnings:
        logger.warning("%s", warning)
    if outcome.replaced:
        logger.info(
            "token file %s for %s kept stale because a replacement token is valid until %s",
            path,
            username,
            outcome.expires_at.astimezone(UTC).isoformat(timespec="seconds"),
        )
    elif not outcome.reused:
        logger.info(
            "renewed token file %s for %s (expires %s)",
            path,
            username,
            outcome.expires_at.astimezone(UTC).isoformat(timespec="seconds"),
        )
    return outcome


async def keep_token_file_valid(path: Path, username: str) -> None:
    """Check the file now, as a restarted service may never run until the next
    check, then again and again; ends only by cancellation."""
    while True:
        try:
            await sync_to_async(renew_token_file)(path, username)
        except (DomainError, DatabaseError, OSError):
            logger.exception("the token file %s was not renewed; trying again later", path)
        await asyncio.sleep(CHECK_SECONDS)


def start_token_renewal(environ: Mapping[str, str] = os.environ) -> asyncio.Task[None] | None:
    """Renew the token file ``environ`` names in the background, if it names one."""
    raw = environ.get(TOKEN_OUTPUT_FILE_ENV, "").strip()
    if not raw:
        return None
    username = environ.get(TOKEN_USERNAME_ENV, "").strip() or DEFAULT_TOKEN_USERNAME
    return asyncio.create_task(keep_token_file_valid(Path(raw).expanduser(), username))
