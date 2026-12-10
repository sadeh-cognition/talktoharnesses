import os
from datetime import timedelta
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

from talktoharnesses.django.database_url import postgres_database
from talktoharnesses.django.http_logging import configure_logging

BASE_DIR = Path(__file__).resolve().parent


def _resolve_env_file() -> Path:
    """Prefer an env file outside the repo tree, shared with agentbahn, so a
    sandboxed harness that mounts this checkout never sees host secrets.

    ``TTH_ENV_FILE``, then agentbahn's own override ``AGENTBAHN_ENV_FILE``, so
    both services read the same file wherever agentbahn keeps it.
    """
    override = os.environ.get("TTH_ENV_FILE") or os.environ.get("AGENTBAHN_ENV_FILE")
    if override:
        return Path(override).expanduser()
    user_env = Path("~/.config/agentbahn/env").expanduser()
    if user_env.is_file():
        return user_env
    return BASE_DIR.parent / ".env"


def _read_secret(path: Path, origin: str) -> str:
    try:
        value = path.expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ImproperlyConfigured(f"{origin} ({path}) cannot be read: {exc.strerror}") from exc
    if not value:
        raise ImproperlyConfigured(f"{origin} ({path}) is empty")
    return value


def _secret(name: str, default: str) -> str:
    """``<name>_FILE`` (the file's content, stripped), else ``<name>``, else a generated file.

    A blank variable counts as unset, as in the proxy container's entrypoint:
    Compose files pass optional values as ``KEY: ${KEY:-}``. The generated file
    is ``$TTH_SECRETS_DIR/<name>``, which that entrypoint writes on first
    start, so ``docker exec`` sessions see the same keys as the server. The
    bare default keeps the local single-host dev flow working and is refused
    when ``TTH_DEBUG`` is off.
    """
    path = os.environ.get(name + "_FILE", "").strip()
    if path:
        return _read_secret(Path(path), name + "_FILE")
    value = os.environ.get(name, "").strip()
    if value:
        return value
    generated_dir = os.environ.get("TTH_SECRETS_DIR", "").strip()
    if generated_dir and (Path(generated_dir) / name).is_file():
        return _read_secret(Path(generated_dir) / name, "TTH_SECRETS_DIR")
    if not DEBUG:
        generated = f", or let the container entrypoint generate {generated_dir}/{name}"
        raise ImproperlyConfigured(
            f"{name} is not configured and TTH_DEBUG is off; set {name} or {name}_FILE"
            + (generated if generated_dir else "")
        )
    return default


def _positive_int(name: str, default: int) -> int:
    """A positive integer variable; blank counts as unset."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ImproperlyConfigured(f"{name} must be a whole number, got {raw!r}") from None
    if value <= 0:
        raise ImproperlyConfigured(f"{name} must be positive, got {value}")
    return value


def _non_negative_int(name: str, default: int) -> int:
    """A non-negative integer variable; blank counts as unset."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ImproperlyConfigured(f"{name} must be a whole number, got {raw!r}") from None
    if value < 0:
        raise ImproperlyConfigured(f"{name} must not be negative, got {value}")
    return value


def _refuse_root_in_service_data() -> None:
    """Refuse root over a database or log directory another user owns.

    ``docker exec`` runs as root in the proxy container, while its server runs
    as ``HOST_UID``: a log file or SQLite journal that root creates there would
    leave the server unable to write it.
    """
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    for name in ("TTH_DB_PATH", "TTH_LOG_FILE"):
        raw = os.environ.get(name, "").strip()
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


# Optional: an instance that gets everything from the process environment (the
# deploy/proxy.Dockerfile container) has no file to load. Existing variables win.
ENV_FILE_PATH = _resolve_env_file()
load_dotenv(ENV_FILE_PATH)
_refuse_root_in_service_data()

configure_logging(log_file=os.environ.get("TTH_LOG_FILE"))

DEBUG = os.environ.get("TTH_DEBUG", "1") == "1"
SECRET_KEY = _secret("TTH_SECRET_KEY", "local-talktoharnesses-host-secret-key-not-for-production")
TALKTOHARNESSES_JWT_SIGNING_KEY = _secret(
    "TALKTOHARNESSES_JWT_SIGNING_KEY", "local-talktoharnesses-jwt-signing-key-32b"
)
# Lifetime of issued API tokens (talktoharnesses_issue_token, the admin, rotation).
TALKTOHARNESSES_TOKEN_TTL = timedelta(days=_positive_int("TALKTOHARNESSES_TOKEN_TTL_DAYS", 30))

USE_TZ = True
# Django's default TIME_ZONE (America/Chicago) is applied to the process clock
# at setup, which stamped log lines five hours behind the UTC timestamps in
# agentbahn's records and the harness journals. Keep every log in UTC.
TIME_ZONE = "UTC"
ALLOWED_HOSTS = [
    host.strip()
    for host in os.environ.get("TTH_ALLOWED_HOSTS", "127.0.0.1,localhost").split(",")
    if host.strip()
]
ROOT_URLCONF = "host.urls"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
AUTH_USER_MODEL = "auth.User"
MIDDLEWARE: list[str] = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "talktoharnesses.django.http_logging.RequestResponseLoggingMiddleware",
]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "talktoharnesses.django",
]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

STATIC_URL = "static/"

# ``TTH_DATABASE_URL`` (postgres:// or postgresql://, libpq parameters such as
# ``sslmode`` or ``connect_timeout`` in its query) selects PostgreSQL; unset or
# blank keeps the SQLite file at ``TTH_DB_PATH``. Copy an existing SQLite
# database into a migrated PostgreSQL one with ``talktoharnesses_copy_database``.
_database_url = os.environ.get("TTH_DATABASE_URL", "").strip()
if _database_url:
    DATABASES = {
        "default": {
            **postgres_database(_database_url, origin="TTH_DATABASE_URL"),
            "CONN_MAX_AGE": _non_negative_int("TTH_DB_CONN_MAX_AGE", 60),
            "CONN_HEALTH_CHECKS": True,
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": os.environ.get("TTH_DB_PATH", "").strip() or str(BASE_DIR / "db.sqlite3"),
            "OPTIONS": {"transaction_mode": "IMMEDIATE"},
        }
    }
