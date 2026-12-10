"""Host settings read secrets from ``*_FILE`` variables, the token lifetime in days and
the database (``TTH_DATABASE_URL``, else the SQLite ``TTH_DB_PATH``), from the env file
they share with agentbahn.

Resolution rules are tested directly against ``host.config``; two subprocess
smoke tests verify the import-time wiring of ``host.settings`` (``load_dotenv``,
root refusal before log creation, and exported Django settings).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured
from host.config import (
    DEFAULT_JWT_SIGNING_KEY,
    DEFAULT_SECRET_KEY,
    load_host_config,
    refuse_root_in_service_data,
    resolve_env_file,
)

from talktoharnesses.django.database_url import postgres_database

REPO_ROOT = Path(__file__).resolve().parents[2]
HOST_DIR = REPO_ROOT / "host"

_PRINT_SETTINGS = (
    "import json, host.settings as s\n"
    "print(json.dumps({'secret': s.SECRET_KEY, 'jwt': s.TALKTOHARNESSES_JWT_SIGNING_KEY,"
    " 'ttl_days': s.TALKTOHARNESSES_TOKEN_TTL.days, 'db': s.DATABASES['default']}))\n"
)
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


def _settings_subprocess(
    tmp_path: Path, *, prelude: str = "", **overrides: str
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
        [sys.executable, "-c", prelude + _PRINT_SETTINGS],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_host_settings_module_import_smoke(tmp_path: Path) -> None:
    """Import ``host.settings`` end-to-end, verifying ``AGENTBAHN_ENV_FILE`` loading."""
    env_file = tmp_path / "agentbahn.env"
    env_file.write_text("TTH_SECRET_KEY=from-agentbahn-env\n")
    result = _settings_subprocess(
        tmp_path,
        TTH_ENV_FILE="",
        AGENTBAHN_ENV_FILE=str(env_file),
        TTH_DB_PATH=str(tmp_path / "tth.sqlite3"),
    )
    assert result.returncode == 0, result.stderr
    values = json.loads(result.stdout.strip().splitlines()[-1])
    assert values["secret"] == "from-agentbahn-env"
    assert values["jwt"] == DEFAULT_JWT_SIGNING_KEY
    assert values["ttl_days"] == 30
    assert values["db"] == {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(tmp_path / "tth.sqlite3"),
        "OPTIONS": {"transaction_mode": "IMMEDIATE"},
    }


def test_local_defaults_without_configuration() -> None:
    cfg = load_host_config({}, base_dir=HOST_DIR)
    assert (cfg.secret_key, cfg.jwt_signing_key, cfg.token_ttl.days) == (
        DEFAULT_SECRET_KEY,
        DEFAULT_JWT_SIGNING_KEY,
        30,
    )


def test_secret_files_win_over_plain_variables(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("  file-secret-key\n")
    jwt = tmp_path / "jwt"
    jwt.write_text("file-jwt-signing-key-with-32-bytes-at-least\n")

    cfg = load_host_config(
        {
            "TTH_SECRET_KEY": "plain-secret",
            "TTH_SECRET_KEY_FILE": str(secret),
            "TALKTOHARNESSES_JWT_SIGNING_KEY": "plain-jwt",
            "TALKTOHARNESSES_JWT_SIGNING_KEY_FILE": str(jwt),
            "TALKTOHARNESSES_TOKEN_TTL_DAYS": "90",
        },
        base_dir=HOST_DIR,
    )

    assert (cfg.secret_key, cfg.jwt_signing_key, cfg.token_ttl.days) == (
        "file-secret-key",
        "file-jwt-signing-key-with-32-bytes-at-least",
        90,
    )


def test_generated_secrets_apply_only_when_nothing_is_configured(tmp_path: Path) -> None:
    generated = tmp_path / "secrets"
    generated.mkdir()
    (generated / "TTH_SECRET_KEY").write_text("generated-secret\n")
    (generated / "TALKTOHARNESSES_JWT_SIGNING_KEY").write_text("generated-jwt-key\n")

    cfg = load_host_config(
        {"TTH_SECRETS_DIR": str(generated), "TTH_SECRET_KEY": "plain-secret"}, base_dir=HOST_DIR
    )

    assert cfg.secret_key == "plain-secret" and cfg.jwt_signing_key == "generated-jwt-key"
    missing = load_host_config({"TTH_SECRETS_DIR": str(tmp_path / "absent")}, base_dir=HOST_DIR)
    assert missing.jwt_signing_key == DEFAULT_JWT_SIGNING_KEY


def test_blank_variables_count_as_unset(tmp_path: Path) -> None:
    """Compose passes optional values as ``KEY: ${KEY:-}``; the entrypoint then generates."""
    generated = tmp_path / "secrets"
    generated.mkdir()
    (generated / "TTH_SECRET_KEY").write_text("generated-secret\n")

    cfg = load_host_config(
        {
            "TTH_SECRETS_DIR": str(generated),
            "TTH_SECRET_KEY": "",
            "TTH_SECRET_KEY_FILE": " ",
            "TALKTOHARNESSES_JWT_SIGNING_KEY": "  ",
            "TALKTOHARNESSES_TOKEN_TTL_DAYS": "",
        },
        base_dir=HOST_DIR,
    )

    assert (cfg.secret_key, cfg.jwt_signing_key, cfg.token_ttl.days) == (
        "generated-secret",
        DEFAULT_JWT_SIGNING_KEY,
        30,
    )


def test_production_refuses_the_local_development_keys(tmp_path: Path) -> None:
    """A container started without root generates no keys; it must not run on known ones."""
    with pytest.raises(
        ImproperlyConfigured, match="TTH_SECRET_KEY is not configured and TTH_DEBUG is off"
    ) as raised:
        load_host_config(
            {"TTH_DEBUG": "0", "TTH_SECRETS_DIR": str(tmp_path / "absent")}, base_dir=HOST_DIR
        )
    assert f"generate {tmp_path / 'absent'}/TTH_SECRET_KEY" in str(raised.value)

    cfg = load_host_config(
        {"TTH_DEBUG": "0", "TTH_SECRET_KEY": "s", "TALKTOHARNESSES_JWT_SIGNING_KEY": "j"},
        base_dir=HOST_DIR,
    )
    assert cfg.debug is False and cfg.secret_key == "s" and cfg.jwt_signing_key == "j"


@pytest.mark.parametrize(
    ("raw", "error"), [("thirty", "must be a whole number"), ("0", "must be positive")]
)
def test_invalid_token_lifetime_fails_clearly(raw: str, error: str) -> None:
    with pytest.raises(ImproperlyConfigured, match=f"TALKTOHARNESSES_TOKEN_TTL_DAYS {error}"):
        load_host_config({"TALKTOHARNESSES_TOKEN_TTL_DAYS": raw}, base_dir=HOST_DIR)


@pytest.mark.parametrize("content", [None, "  \n"])
def test_missing_or_empty_secret_file_fails_loudly(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "secret"
    if content is not None:
        path.write_text(content)

    expected = "is empty" if content is not None else "cannot be read"
    with pytest.raises(ImproperlyConfigured, match=f"TTH_SECRET_KEY_FILE.*{expected}"):
        load_host_config({"TTH_SECRET_KEY_FILE": str(path)}, base_dir=HOST_DIR)


def test_agentbahn_env_file_override_is_shared(tmp_path: Path) -> None:
    env_file = tmp_path / "agentbahn.env"
    tth_env = tmp_path / "tth.env"

    assert resolve_env_file({"AGENTBAHN_ENV_FILE": str(env_file)}, base_dir=HOST_DIR) == env_file
    assert (
        resolve_env_file(
            {"TTH_ENV_FILE": str(tth_env), "AGENTBAHN_ENV_FILE": str(env_file)}, base_dir=HOST_DIR
        )
        == tth_env
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a data directory root does not own")
def test_root_is_refused_over_the_service_users_data(tmp_path: Path) -> None:
    """``docker exec`` runs as root; files it created would lock the server out."""
    with pytest.raises(
        ImproperlyConfigured,
        match=f"running as root, but {tmp_path} \\(TTH_DB_PATH\\) belongs to uid",
    ):
        refuse_root_in_service_data({"TTH_DB_PATH": str(tmp_path / "db.sqlite3")}, euid=0)

    # Without a service-owned path there is nothing to protect.
    absent = tmp_path / "absent"
    refuse_root_in_service_data(
        {"TTH_DB_PATH": str(absent / "db.sqlite3"), "TTH_LOG_FILE": str(absent / "tth.log")},
        euid=0,
    )

    # Subprocess check: host.settings refuses root before configure_logging creates TTH_LOG_FILE.
    as_root = "import os\nos.geteuid = lambda: 0\n"
    result = _settings_subprocess(
        tmp_path, prelude=as_root, TTH_DB_PATH=str(tmp_path / "db.sqlite3")
    )
    assert result.returncode != 0
    assert f"running as root, but {tmp_path} (TTH_DB_PATH) belongs to uid" in result.stderr
    assert not (tmp_path / "tth.log").exists()


@pytest.mark.parametrize("url", [None, "", "  "])
def test_sqlite_stays_the_default_database(tmp_path: Path, url: str | None) -> None:
    overrides = {"TTH_DB_PATH": str(tmp_path / "tth.sqlite3")}
    if url is not None:
        overrides["TTH_DATABASE_URL"] = url

    database = load_host_config(overrides, base_dir=HOST_DIR).database

    assert database == {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(tmp_path / "tth.sqlite3"),
        "OPTIONS": {"transaction_mode": "IMMEDIATE"},
    }


def test_database_url_selects_postgres() -> None:
    url = "postgres://tth:p%40ss%20word@127.0.0.1:5433/talktoharnesses?connect_timeout=10"

    database = load_host_config({"TTH_DATABASE_URL": url}, base_dir=HOST_DIR).database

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


def test_database_url_conn_max_age_override() -> None:
    url = "postgres://tth:pw@127.0.0.1:5433/talktoharnesses"
    zero = load_host_config(
        {"TTH_DATABASE_URL": url, "TTH_DB_CONN_MAX_AGE": "0"}, base_dir=HOST_DIR
    ).database
    assert zero["CONN_MAX_AGE"] == 0
    assert zero["CONN_HEALTH_CHECKS"] is True

    custom = load_host_config(
        {"TTH_DATABASE_URL": url, "TTH_DB_CONN_MAX_AGE": "120"}, base_dir=HOST_DIR
    ).database
    assert custom["CONN_MAX_AGE"] == 120

    with pytest.raises(
        ImproperlyConfigured,
        match="TTH_DB_CONN_MAX_AGE must not be negative, got -5",
    ):
        load_host_config({"TTH_DATABASE_URL": url, "TTH_DB_CONN_MAX_AGE": "-5"}, base_dir=HOST_DIR)


def test_database_url_with_another_scheme_fails_without_the_password() -> None:
    with pytest.raises(
        ImproperlyConfigured,
        match="TTH_DATABASE_URL must start with postgres:// or postgresql://, not mysql://",
    ) as raised:
        load_host_config({"TTH_DATABASE_URL": "mysql://u:hunter2@db/tth"}, base_dir=HOST_DIR)
    assert "hunter2" not in str(raised.value)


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
