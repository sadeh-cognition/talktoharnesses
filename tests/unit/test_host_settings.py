"""Host settings read secrets from ``*_FILE`` variables, the token lifetime in days and
the database (``TTH_DATABASE_URL``, else the SQLite ``TTH_DB_PATH``), from the env file
they share with agentbahn.

Each case imports ``host.settings`` in a subprocess: the module loads an env
file into ``os.environ`` and configures logging at import time.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured

from talktoharnesses.django.database_url import postgres_database

REPO_ROOT = Path(__file__).resolve().parents[2]

_PRINT_SETTINGS = (
    "import json, host.settings as s\n"
    "print(json.dumps({'secret': s.SECRET_KEY, 'jwt': s.TALKTOHARNESSES_JWT_SIGNING_KEY,"
    " 'ttl_days': s.TALKTOHARNESSES_TOKEN_TTL.days}))\n"
)
_PRINT_DATABASE = "import json, host.settings as s\nprint(json.dumps(s.DATABASES['default']))\n"
_NAMES = (
    "TTH_DATABASE_URL",
    "TTH_DB_PATH",
    "TTH_SECRET_KEY",
    "TTH_SECRET_KEY_FILE",
    "TALKTOHARNESSES_JWT_SIGNING_KEY",
    "TALKTOHARNESSES_JWT_SIGNING_KEY_FILE",
    "TALKTOHARNESSES_TOKEN_TTL_DAYS",
    "TTH_SECRETS_DIR",
    "TTH_DEBUG",
)


def _settings(
    tmp_path: Path, *, prelude: str = "", script: str = _PRINT_SETTINGS, **overrides: str
) -> subprocess.CompletedProcess[str]:
    env_file = tmp_path / "empty.env"
    env_file.touch()
    env = {key: value for key, value in os.environ.items() if key not in _NAMES}
    env.update(
        {
            "TTH_ENV_FILE": str(env_file),
            "TTH_LOG_FILE": str(tmp_path / "tth.log"),
            "OTEL_EXPORTER_OTLP_ENDPOINT": "false",
            **overrides,
        }
    )
    return subprocess.run(
        [sys.executable, "-c", prelude + script],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _values(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_local_defaults_without_configuration(tmp_path: Path) -> None:
    values = _values(_settings(tmp_path))
    assert values == {
        "secret": "local-talktoharnesses-host-secret-key-not-for-production",
        "jwt": "local-talktoharnesses-jwt-signing-key-32b",
        "ttl_days": 30,
    }


def test_secret_files_win_over_plain_variables(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("  file-secret-key\n")
    jwt = tmp_path / "jwt"
    jwt.write_text("file-jwt-signing-key-with-32-bytes-at-least\n")

    values = _values(
        _settings(
            tmp_path,
            TTH_SECRET_KEY="plain-secret",
            TTH_SECRET_KEY_FILE=str(secret),
            TALKTOHARNESSES_JWT_SIGNING_KEY="plain-jwt",
            TALKTOHARNESSES_JWT_SIGNING_KEY_FILE=str(jwt),
            TALKTOHARNESSES_TOKEN_TTL_DAYS="90",
        )
    )

    assert values == {
        "secret": "file-secret-key",
        "jwt": "file-jwt-signing-key-with-32-bytes-at-least",
        "ttl_days": 90,
    }


def test_generated_secrets_apply_only_when_nothing_is_configured(tmp_path: Path) -> None:
    generated = tmp_path / "secrets"
    generated.mkdir()
    (generated / "TTH_SECRET_KEY").write_text("generated-secret\n")
    (generated / "TALKTOHARNESSES_JWT_SIGNING_KEY").write_text("generated-jwt-key\n")

    values = _values(
        _settings(tmp_path, TTH_SECRETS_DIR=str(generated), TTH_SECRET_KEY="plain-secret")
    )

    assert values["secret"] == "plain-secret" and values["jwt"] == "generated-jwt-key"
    missing = _values(_settings(tmp_path, TTH_SECRETS_DIR=str(tmp_path / "absent")))
    assert missing["jwt"] == "local-talktoharnesses-jwt-signing-key-32b"


def test_blank_variables_count_as_unset(tmp_path: Path) -> None:
    """Compose passes optional values as ``KEY: ${KEY:-}``; the entrypoint then generates."""
    generated = tmp_path / "secrets"
    generated.mkdir()
    (generated / "TTH_SECRET_KEY").write_text("generated-secret\n")

    values = _values(
        _settings(
            tmp_path,
            TTH_SECRETS_DIR=str(generated),
            TTH_SECRET_KEY="",
            TTH_SECRET_KEY_FILE=" ",
            TALKTOHARNESSES_JWT_SIGNING_KEY="  ",
            TALKTOHARNESSES_TOKEN_TTL_DAYS="",
        )
    )

    assert values == {
        "secret": "generated-secret",
        "jwt": "local-talktoharnesses-jwt-signing-key-32b",
        "ttl_days": 30,
    }


def test_production_refuses_the_local_development_keys(tmp_path: Path) -> None:
    """A container started without root generates no keys; it must not run on known ones."""
    result = _settings(tmp_path, TTH_DEBUG="0", TTH_SECRETS_DIR=str(tmp_path / "absent"))

    assert result.returncode != 0
    assert "ImproperlyConfigured: TTH_SECRET_KEY is not configured and TTH_DEBUG is off" in (
        result.stderr
    )
    assert f"generate {tmp_path / 'absent'}/TTH_SECRET_KEY" in result.stderr
    configured = _settings(
        tmp_path, TTH_DEBUG="0", TTH_SECRET_KEY="s", TALKTOHARNESSES_JWT_SIGNING_KEY="j"
    )
    # Plain variables apply without files.
    values = _values(configured)
    assert values["secret"] == "s" and values["jwt"] == "j"


@pytest.mark.parametrize(
    ("raw", "error"), [("thirty", "must be a whole number"), ("0", "must be positive")]
)
def test_invalid_token_lifetime_fails_clearly(tmp_path: Path, raw: str, error: str) -> None:
    result = _settings(tmp_path, TALKTOHARNESSES_TOKEN_TTL_DAYS=raw)

    assert result.returncode != 0
    assert f"ImproperlyConfigured: TALKTOHARNESSES_TOKEN_TTL_DAYS {error}" in result.stderr


@pytest.mark.parametrize("content", [None, "  \n"])
def test_missing_or_empty_secret_file_fails_loudly(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "secret"
    if content is not None:
        path.write_text(content)

    result = _settings(tmp_path, TTH_SECRET_KEY_FILE=str(path))

    assert result.returncode != 0
    assert "ImproperlyConfigured: TTH_SECRET_KEY_FILE" in result.stderr
    expected = "is empty" if content is not None else "cannot be read"
    assert expected in result.stderr


def test_agentbahn_env_file_override_is_shared(tmp_path: Path) -> None:
    env_file = tmp_path / "agentbahn.env"
    env_file.write_text("TTH_SECRET_KEY=from-agentbahn-env\n")

    values = _values(_settings(tmp_path, TTH_ENV_FILE="", AGENTBAHN_ENV_FILE=str(env_file)))

    assert values["secret"] == "from-agentbahn-env"
    # TTH_ENV_FILE still wins over agentbahn's override.
    assert _values(_settings(tmp_path, AGENTBAHN_ENV_FILE=str(env_file)))["secret"] == (
        "local-talktoharnesses-host-secret-key-not-for-production"
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a data directory root does not own")
def test_root_is_refused_over_the_service_users_data(tmp_path: Path) -> None:
    """``docker exec`` runs as root; files it created would lock the server out."""
    as_root = "import os\nos.geteuid = lambda: 0\n"

    result = _settings(tmp_path, prelude=as_root, TTH_DB_PATH=str(tmp_path / "db.sqlite3"))

    assert result.returncode != 0
    assert f"running as root, but {tmp_path} (TTH_DB_PATH) belongs to uid" in result.stderr
    assert not (tmp_path / "tth.log").exists()
    # Without a service-owned path there is nothing to protect.
    absent = tmp_path / "absent"
    assert _values(
        _settings(
            tmp_path,
            prelude=as_root,
            TTH_DB_PATH=str(absent / "db.sqlite3"),
            TTH_LOG_FILE=str(absent / "tth.log"),
        )
    )


@pytest.mark.parametrize("url", [None, "", "  "])
def test_sqlite_stays_the_default_database(tmp_path: Path, url: str | None) -> None:
    overrides = {"TTH_DB_PATH": str(tmp_path / "tth.sqlite3")}
    if url is not None:
        overrides["TTH_DATABASE_URL"] = url

    database = _values(_settings(tmp_path, script=_PRINT_DATABASE, **overrides))

    assert database == {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(tmp_path / "tth.sqlite3"),
        "OPTIONS": {"transaction_mode": "IMMEDIATE"},
    }


def test_database_url_selects_postgres(tmp_path: Path) -> None:
    url = "postgres://tth:p%40ss%20word@127.0.0.1:5433/talktoharnesses?connect_timeout=10"

    database = _values(_settings(tmp_path, script=_PRINT_DATABASE, TTH_DATABASE_URL=url))

    # The SQLite-only transaction_mode stays out of the PostgreSQL options,
    # and connection persistence defaults to 60s with health checks enabled.
    assert database == {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "talktoharnesses",
        "USER": "tth",
        "PASSWORD": "p@ss word",
        "HOST": "127.0.0.1",
        "PORT": "5433",
        "OPTIONS": {"connect_timeout": "10"},
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
    }


def test_database_url_conn_max_age_override(tmp_path: Path) -> None:
    url = "postgres://tth:pw@127.0.0.1:5433/talktoharnesses"
    zero = _values(
        _settings(tmp_path, script=_PRINT_DATABASE, TTH_DATABASE_URL=url, TTH_DB_CONN_MAX_AGE="0")
    )
    assert zero["CONN_MAX_AGE"] == 0
    assert zero["CONN_HEALTH_CHECKS"] is True

    custom = _values(
        _settings(tmp_path, script=_PRINT_DATABASE, TTH_DATABASE_URL=url, TTH_DB_CONN_MAX_AGE="120")
    )
    assert custom["CONN_MAX_AGE"] == 120

    invalid = _settings(
        tmp_path, script=_PRINT_DATABASE, TTH_DATABASE_URL=url, TTH_DB_CONN_MAX_AGE="-5"
    )
    assert invalid.returncode != 0
    assert "TTH_DB_CONN_MAX_AGE must not be negative, got -5" in invalid.stderr


def test_database_url_with_another_scheme_fails_without_the_password(tmp_path: Path) -> None:
    result = _settings(
        tmp_path, script=_PRINT_DATABASE, TTH_DATABASE_URL="mysql://u:hunter2@db/tth"
    )

    assert result.returncode != 0
    assert (
        "ImproperlyConfigured: TTH_DATABASE_URL must start with postgres:// or postgresql://, "
        "not mysql://"
    ) in result.stderr
    assert "hunter2" not in result.stderr


def test_postgres_database_maps_every_part() -> None:
    database = postgres_database(
        "postgresql://user%3Aname:se%2Fcret@Db.Example:6543/my%20db?sslmode=require&application_name="
    )

    assert database == {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "my db",
        "USER": "user:name",
        "PASSWORD": "se/cret",
        "HOST": "Db.Example",
        "PORT": "6543",
        "OPTIONS": {"sslmode": "require", "application_name": ""},
    }


@pytest.mark.parametrize(
    ("url", "host", "port"),
    [
        ("postgres:///tth", "", ""),
        ("postgres://%2Fvar%2Frun%2FPostgreSQL/tth", "/var/run/PostgreSQL", ""),
        ("postgres://u@[::1]:5432/tth", "::1", "5432"),
    ],
)
def test_postgres_database_hosts(url: str, host: str, port: str) -> None:
    database = postgres_database(url)

    assert (database["HOST"], database["PORT"]) == (host, port)


@pytest.mark.parametrize(
    ("url", "error"),
    [
        ("sqlite:///db.sqlite3", "must start with postgres:// or postgresql://, not sqlite://"),
        ("127.0.0.1:5432/tth", "must start with postgres:// or postgresql://"),
        ("postgres://u:p@host:5432", "must name one database"),
        ("postgres://u:p@host:5432/a/b", "must name one database"),
        ("postgres://u:p@host:port/tth", "is not a valid URL"),
        ("postgres://u:p@host/tth?sslmode=require&sslmode=disable", "repeats the query parameter"),
    ],
)
def test_postgres_database_refuses(url: str, error: str) -> None:
    with pytest.raises(ImproperlyConfigured, match=f"^TTH_DATABASE_URL {error}") as raised:
        postgres_database(url, origin="TTH_DATABASE_URL")

    assert ":p@" not in str(raised.value)


@pytest.mark.parametrize(
    "url",
    [
        "postgres://tth:hunter2#x@db/tth",
        "postgres://tth:hunter2?x@db/tth",
        "postgres://tth:hunter2/x@db/tth",
    ],
)
def test_postgres_database_never_repeats_an_unencoded_password(url: str) -> None:
    with pytest.raises(ImproperlyConfigured, match="is not a valid URL") as raised:
        postgres_database(url, origin="TTH_DATABASE_URL")

    assert "hunter2" not in str(raised.value)
