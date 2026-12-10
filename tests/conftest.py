"""Root test configuration."""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

# A started lifespan must never reclaim the developer's real sandbox scopes.
os.environ.setdefault("TTH_SANDBOX_REAPER", "0")

# Modules whose tests wait on real timers, leases, or subprocesses (isolated
# installs, fresh interpreters). ``-n ... --dist=worksteal`` hands each worker
# a contiguous slice of the collection, so spreading these evenly through it
# keeps any one worker from holding a long chain of slow tests at the end of
# the run while the others sit idle.
_SLOW_MODULES = frozenset(
    {
        "tests/test_packaging.py",
        "tests/unit/test_host_telemetry.py",
        "tests/test_docs_ops.py",
        "tests/unit/remote/test_workspace_runner.py",
        "tests/unit/gateway/test_gateway_http.py",
        "tests/runtime/test_runtime_manager.py",
        "tests/e2e/test_startup_failure_events.py",
        "tests/unit/application/test_command_processor.py",
    }
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    slow = [item for item in items if item.nodeid.split("::", 1)[0] in _SLOW_MODULES]
    if not slow or len(slow) == len(items):
        return
    fast = [item for item in items if item.nodeid.split("::", 1)[0] not in _SLOW_MODULES]
    stride = len(fast) / len(slow)
    ordered: list[pytest.Item] = []
    for index, slow_item in enumerate(slow):
        ordered.extend(fast[round(index * stride) : round((index + 1) * stride)])
        ordered.append(slow_item)
    items[:] = ordered


def _close_sync_to_async_connections() -> None:
    """Close the connections Django opened in asgiref's ``sync_to_async`` thread.

    Async tests reach the ORM through that one long-lived thread, whose
    connection otherwise stays open to the end of the session, and
    PostgreSQL's ``DROP DATABASE`` of the test database waits 5 s for it.
    """
    try:
        from asgiref.sync import SyncToAsync
        from django.conf import settings
        from django.db import connections
    except ImportError:
        return
    if settings.configured:
        SyncToAsync.single_thread_executor.submit(connections.close_all).result()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None, object, object]:
    # The last test's teardown also tears down the session's test databases.
    if nextitem is None:
        _close_sync_to_async_connections()
    return (yield)


def _sqlite_template_path() -> Path | None:
    """Path to a migrated SQLite template keyed by Django/SQLite versions and migrations."""
    try:
        import django
        from django.conf import settings
    except ImportError:
        return None
    root = Path(__file__).resolve().parent.parent
    migrations_dir = root / "src" / "talktoharnesses" / "django" / "migrations"
    digest = hashlib.sha256()
    digest.update(f"{django.__version__}\0{sqlite3.sqlite_version}\0".encode())
    digest.update(
        f"{getattr(settings, 'AUTH_USER_MODEL', '')}\0"
        f"{getattr(settings, 'DEFAULT_AUTO_FIELD', '')}\0".encode()
    )
    for app in settings.INSTALLED_APPS:
        digest.update(f"{app}\0".encode())
    for path in sorted(migrations_dir.glob("[0-9]*.py")):
        if path.is_file():
            digest.update(f"{path.name}\0".encode())
            digest.update(path.read_bytes())
    uid = os.getuid() if hasattr(os, "getuid") else "user"
    cache_dir = Path(tempfile.gettempdir()) / f"tth-pytest-sqlite-{uid}"
    cache_dir.mkdir(mode=0o700, exist_ok=True)
    return cache_dir / f"{digest.hexdigest()[:16]}.db"


def _restore_sqlite_template(connection: Any, template: Path) -> str:
    """Populate ``connection``'s shared in-memory DB from the migrated ``template``."""
    from django.conf import settings

    old_name: str = connection.settings_dict["NAME"]
    test_database_name: str = connection.creation._get_test_db_name()
    connection.close()
    settings.DATABASES[connection.alias]["NAME"] = test_database_name
    connection.settings_dict["NAME"] = test_database_name
    try:
        connection.ensure_connection()
        with contextlib.closing(
            sqlite3.connect(f"{template.as_uri()}?mode=ro", uri=True)
        ) as source:
            source.backup(connection.connection)
    except (sqlite3.DatabaseError, OSError):
        connection.close()
        settings.DATABASES[connection.alias]["NAME"] = old_name
        connection.settings_dict["NAME"] = old_name
        raise
    return test_database_name


def _save_sqlite_template(connection: Any, template: Path) -> None:
    tmp_file = template.with_name(f"{template.name}.{os.getpid()}.tmp")
    try:
        with contextlib.closing(sqlite3.connect(tmp_file)) as target:
            connection.connection.backup(target)
        os.replace(tmp_file, template)
    finally:
        if tmp_file.exists():
            tmp_file.unlink()


@pytest.fixture(scope="session")
def django_db_modify_db_settings(
    django_db_modify_db_settings_parallel_suffix: None,
    django_db_use_migrations: bool,
    django_db_keepdb: bool,
    django_db_createdb: bool,
) -> Generator[None, None, None]:
    """Migrate an in-memory SQLite test DB once and share it via ``sqlite3.backup``.

    Hooks ``create_test_db`` via ``pytest-django``'s public settings fixture so
    ``django_db_setup``, PostgreSQL, ``--reuse-db``, and teardown stay untouched.
    """
    try:
        from django.db import connections
    except ImportError:
        yield
        return

    default_connection: Any = connections["default"]
    can_cache = (
        os.name != "nt"
        and django_db_use_migrations
        and not django_db_keepdb
        and default_connection.vendor == "sqlite"
        and default_connection.creation.is_in_memory_db(
            default_connection.creation._get_test_db_name()
        )
    )
    template = _sqlite_template_path() if can_cache else None
    if template is None:
        yield
        return

    original_create_test_db = default_connection.creation.create_test_db

    def _cached_create_test_db(
        verbosity: int = 1,
        autoclobber: bool = False,
        serialize: bool = True,
        keepdb: bool = False,
    ) -> str:
        if keepdb or serialize or default_connection.settings_dict["TEST"].get("MIGRATE") is False:
            return str(
                original_create_test_db(
                    verbosity=verbosity,
                    autoclobber=autoclobber,
                    serialize=serialize,
                    keepdb=keepdb,
                )
            )
        import fcntl

        lock_path = template.with_suffix(".lock")
        with lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            if template.is_file() and not django_db_createdb:
                try:
                    return _restore_sqlite_template(default_connection, template)
                except (sqlite3.DatabaseError, OSError):
                    with contextlib.suppress(OSError):
                        template.unlink()
            test_database_name = str(
                original_create_test_db(
                    verbosity=verbosity,
                    autoclobber=autoclobber,
                    serialize=serialize,
                    keepdb=keepdb,
                )
            )
            _save_sqlite_template(default_connection, template)
            return test_database_name

    default_connection.creation.create_test_db = _cached_create_test_db
    try:
        yield
    finally:
        default_connection.creation.create_test_db = original_create_test_db
