"""Host settings read secrets from ``*_FILE`` variables and the token lifetime in days,
from the env file they share with agentbahn.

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

REPO_ROOT = Path(__file__).resolve().parents[2]

_PRINT_SETTINGS = (
    "import json, host.settings as s\n"
    "print(json.dumps({'secret': s.SECRET_KEY, 'jwt': s.TALKTOHARNESSES_JWT_SIGNING_KEY,"
    " 'ttl_days': s.TALKTOHARNESSES_TOKEN_TTL.days}))\n"
)
_NAMES = (
    "TTH_SECRET_KEY",
    "TTH_SECRET_KEY_FILE",
    "TALKTOHARNESSES_JWT_SIGNING_KEY",
    "TALKTOHARNESSES_JWT_SIGNING_KEY_FILE",
    "TALKTOHARNESSES_TOKEN_TTL_DAYS",
    "TTH_SECRETS_DIR",
    "TTH_DEBUG",
)


def _settings(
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


def test_plain_variables_apply_without_files(tmp_path: Path) -> None:
    values = _values(
        _settings(tmp_path, TTH_SECRET_KEY="plain-secret", TALKTOHARNESSES_JWT_SIGNING_KEY="j")
    )
    assert values["secret"] == "plain-secret" and values["jwt"] == "j"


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
    assert _values(configured)["secret"] == "s"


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
