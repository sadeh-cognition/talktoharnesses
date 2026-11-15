"""PostgreSQL Django settings for CI / opt-in local runs.

Selected with ``DJANGO_SETTINGS_MODULE=tests.django_settings_postgres``; the
database comes from ``DATABASE_URL``, else the ``POSTGRES_*`` variables.
"""

from __future__ import annotations

import os

from tests.django_settings import *  # noqa: F403

from talktoharnesses.django.database_url import postgres_database

_db_url = os.environ.get("DATABASE_URL", "")
if _db_url.startswith("postgres"):
    # DATABASE_URL=postgres://user:pass@host:port/db
    _default = postgres_database(_db_url, origin="DATABASE_URL")
else:
    _default = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("POSTGRES_DB", "talktoharnesses"),
        "USER": os.environ.get("POSTGRES_USER", "postgres"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD", "postgres"),
        "HOST": os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        "PORT": os.environ.get("POSTGRES_PORT", "5432"),
    }

DATABASES.update({"default": _default})  # noqa: F405
