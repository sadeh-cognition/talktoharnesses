"""Pure configuration resolution helpers for ``host.settings``.

Kept separate from ``host.settings`` so unit tests can exercise env-file
precedence, secret files, root checks, and database URL parsing without
triggering module-import side effects (``load_dotenv`` and logging setup).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from django.core.exceptions import ImproperlyConfigured

from talktoharnesses.django.database_url import postgres_database

DEFAULT_SECRET_KEY = "local-talktoharnesses-host-secret-key-not-for-production"
DEFAULT_JWT_SIGNING_KEY = "local-talktoharnesses-jwt-signing-key-32b"


def resolve_env_file(environ: Mapping[str, str], *, base_dir: Path) -> Path:
    """Prefer an env file outside the repo tree, shared with agentbahn, so a
    sandboxed harness that mounts this checkout never sees host secrets.

    ``TTH_ENV_FILE``, then agentbahn's own override ``AGENTBAHN_ENV_FILE``, so
    both services read the same file wherever agentbahn keeps it.
    """
    override = environ.get("TTH_ENV_FILE") or environ.get("AGENTBAHN_ENV_FILE")
    if override:
        return Path(override).expanduser()
    user_env = Path("~/.config/agentbahn/env").expanduser()
    if user_env.is_file():
        return user_env
    return base_dir.parent / ".env"


def read_secret(path: Path, origin: str) -> str:
    try:
        value = path.expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ImproperlyConfigured(f"{origin} ({path}) cannot be read: {exc.strerror}") from exc
    if not value:
        raise ImproperlyConfigured(f"{origin} ({path}) is empty")
    return value


def resolve_secret(environ: Mapping[str, str], name: str, default: str, *, debug: bool) -> str:
    """``<name>_FILE`` (the file's content, stripped), else ``<name>``, else a generated file.

    A blank variable counts as unset, as in the proxy container's entrypoint:
    Compose files pass optional values as ``KEY: ${KEY:-}``. The generated file
    is ``$TTH_SECRETS_DIR/<name>``, which that entrypoint writes on first
    start, so ``docker exec`` sessions see the same keys as the server. The
    bare default keeps the local single-host dev flow working and is refused
    when ``TTH_DEBUG`` is off.
    """
    path = environ.get(name + "_FILE", "").strip()
    if path:
        return read_secret(Path(path), name + "_FILE")
    value = environ.get(name, "").strip()
    if value:
        return value
    generated_dir = environ.get("TTH_SECRETS_DIR", "").strip()
    if generated_dir and (Path(generated_dir) / name).is_file():
        return read_secret(Path(generated_dir) / name, "TTH_SECRETS_DIR")
    if not debug:
        generated = f", or let the container entrypoint generate {generated_dir}/{name}"
        raise ImproperlyConfigured(
            f"{name} is not configured and TTH_DEBUG is off; set {name} or {name}_FILE"
            + (generated if generated_dir else "")
        )
    return default


def positive_int(environ: Mapping[str, str], name: str, default: int) -> int:
    """A positive integer variable; blank counts as unset."""
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ImproperlyConfigured(f"{name} must be a whole number, got {raw!r}") from None
    if value <= 0:
        raise ImproperlyConfigured(f"{name} must be positive, got {value}")
    return value


def non_negative_int(environ: Mapping[str, str], name: str, default: int) -> int:
    """A non-negative integer variable; blank counts as unset."""
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ImproperlyConfigured(f"{name} must be a whole number, got {raw!r}") from None
    if value < 0:
        raise ImproperlyConfigured(f"{name} must not be negative, got {value}")
    return value


def refuse_root_in_service_data(environ: Mapping[str, str], *, euid: int | None = None) -> None:
    """Refuse root over a database or log directory another user owns.

    ``docker exec`` runs as root in the proxy container, while its server runs
    as ``HOST_UID``: a log file or SQLite journal that root creates there would
    leave the server unable to write it.
    """
    effective_uid = euid if euid is not None else (os.geteuid() if hasattr(os, "geteuid") else None)
    if effective_uid != 0:
        return
    for name in ("TTH_DB_PATH", "TTH_LOG_FILE"):
        raw = environ.get(name, "").strip()
        if not raw:
            continue
        directory = Path(raw).expanduser().parent
        try:
            owner = directory.stat().st_uid
        except OSError:
            continue
        if owner != 0:
            raise ImproperlyConfigured(
                f"running as root, but {directory} ({name}) belongs to uid {owner}; run as "
                f"that user (docker exec -u {owner} ..., or the container entrypoint's "
                "manage subcommand) so the server can still write its files"
            )


def resolve_database(environ: Mapping[str, str], *, base_dir: Path) -> dict[str, Any]:
    """``TTH_DATABASE_URL`` selects PostgreSQL; unset or blank keeps SQLite at ``TTH_DB_PATH``."""
    database_url = environ.get("TTH_DATABASE_URL", "").strip()
    if database_url:
        return {
            **postgres_database(database_url, origin="TTH_DATABASE_URL"),
            "CONN_MAX_AGE": non_negative_int(environ, "TTH_DB_CONN_MAX_AGE", 60),
            "CONN_HEALTH_CHECKS": True,
        }
    return {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": environ.get("TTH_DB_PATH", "").strip() or str(base_dir / "db.sqlite3"),
        "OPTIONS": {"transaction_mode": "IMMEDIATE"},
    }


def resolve_token_ttl(environ: Mapping[str, str]) -> timedelta:
    return timedelta(days=positive_int(environ, "TALKTOHARNESSES_TOKEN_TTL_DAYS", 30))


@dataclass(frozen=True)
class HostConfig:
    """Resolved runtime settings for ``host.settings``."""

    debug: bool
    secret_key: str
    jwt_signing_key: str
    token_ttl: timedelta
    allowed_hosts: list[str]
    database: dict[str, Any]


def load_host_config(environ: Mapping[str, str], *, base_dir: Path) -> HostConfig:
    """Resolve all Django host settings from ``environ`` without side effects."""
    debug = environ.get("TTH_DEBUG", "1") == "1"
    return HostConfig(
        debug=debug,
        secret_key=resolve_secret(environ, "TTH_SECRET_KEY", DEFAULT_SECRET_KEY, debug=debug),
        jwt_signing_key=resolve_secret(
            environ, "TALKTOHARNESSES_JWT_SIGNING_KEY", DEFAULT_JWT_SIGNING_KEY, debug=debug
        ),
        token_ttl=resolve_token_ttl(environ),
        allowed_hosts=[
            host.strip()
            for host in environ.get("TTH_ALLOWED_HOSTS", "127.0.0.1,localhost").split(",")
            if host.strip()
        ],
        database=resolve_database(environ, base_dir=base_dir),
    )
