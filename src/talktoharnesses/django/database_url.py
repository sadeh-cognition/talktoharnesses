"""Django ``DATABASES`` entries from a PostgreSQL URL.

Imported by ``host/settings.py`` (``TTH_DATABASE_URL``) and the PostgreSQL test
settings (``DATABASE_URL``) while settings load, so it must not touch the app
registry or a database connection.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from django.core.exceptions import ImproperlyConfigured

__all__ = ["postgres_database"]

_SCHEMES = frozenset({"postgres", "postgresql"})


def postgres_database(url: str, *, origin: str = "database URL") -> dict[str, Any]:
    """Return a ``DATABASES`` entry for ``postgres[ql]://user:pass@host:port/name?opt=v``.

    The user, password, host and name are percent-decoded, so a password may
    hold any character and a Unix socket directory may be given as the host
    (``%2Fvar%2Frun%2Fpostgresql``). Query parameters, which are libpq
    connection parameters such as ``sslmode`` or ``connect_timeout``, become
    ``OPTIONS``. Anything else, a repeated parameter or a missing database
    name raises :class:`ImproperlyConfigured` naming ``origin``; the message
    never repeats the URL, which holds the password.
    """
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        # The ValueError's text can hold the password: an unencoded "/", "?" or
        # "#" in it ends the host part early, and the rest is read as the port.
        raise ImproperlyConfigured(
            f"{origin} is not a valid URL: check the port, and percent-encode "
            '"/", "?", "#" and "@" in the user name and password'
        ) from None
    if parts.scheme not in _SCHEMES:
        raise ImproperlyConfigured(
            f"{origin} must start with postgres:// or postgresql://, not {parts.scheme or '(none)'}://"
        )
    name = unquote(parts.path.removeprefix("/"))
    if not name or "/" in name:
        raise ImproperlyConfigured(f"{origin} must name one database in its path")
    options: dict[str, str] = {}
    for key, value in parse_qsl(parts.query, keep_blank_values=True, strict_parsing=False):
        if key in options:
            raise ImproperlyConfigured(f"{origin} repeats the query parameter {key}")
        options[key] = value
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": name,
        "USER": unquote(parts.username or ""),
        "PASSWORD": unquote(parts.password or ""),
        "HOST": _host(parts.netloc),
        "PORT": str(port) if port is not None else "",
        "OPTIONS": options,
    }


def _host(netloc: str) -> str:
    """The host of ``netloc``, percent-decoded and with its case kept.

    ``SplitResult.hostname`` lowercases, which would change a socket directory.
    """
    host = netloc.rpartition("@")[2]
    if host.startswith("["):
        return host[1 : host.find("]")]
    return unquote(host.partition(":")[0])
