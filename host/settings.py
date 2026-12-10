import os
from pathlib import Path

from dotenv import load_dotenv

from host.config import (
    DEFAULT_JWT_SIGNING_KEY,
    DEFAULT_SECRET_KEY,
    refuse_root_in_service_data,
    resolve_database,
    resolve_env_file,
    resolve_secret,
    resolve_token_ttl,
)
from talktoharnesses.django.http_logging import configure_logging

BASE_DIR = Path(__file__).resolve().parent

# Optional: an instance that gets everything from the process environment (the
# deploy/proxy.Dockerfile container) has no file to load. Existing variables win.
ENV_FILE_PATH = resolve_env_file(os.environ, base_dir=BASE_DIR)
load_dotenv(ENV_FILE_PATH)
refuse_root_in_service_data(os.environ)

configure_logging(log_file=os.environ.get("TTH_LOG_FILE"))

DEBUG = os.environ.get("TTH_DEBUG", "1") == "1"
SECRET_KEY = resolve_secret(os.environ, "TTH_SECRET_KEY", DEFAULT_SECRET_KEY, debug=DEBUG)
TALKTOHARNESSES_JWT_SIGNING_KEY = resolve_secret(
    os.environ, "TALKTOHARNESSES_JWT_SIGNING_KEY", DEFAULT_JWT_SIGNING_KEY, debug=DEBUG
)
# Lifetime of issued API tokens (talktoharnesses_issue_token, the admin, rotation).
TALKTOHARNESSES_TOKEN_TTL = resolve_token_ttl(os.environ)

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
DATABASES = {"default": resolve_database(os.environ, base_dir=BASE_DIR)}
