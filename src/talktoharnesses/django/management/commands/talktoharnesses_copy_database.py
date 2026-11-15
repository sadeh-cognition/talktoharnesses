"""Copy a SQLite TalkToHarnesses database into a migrated, empty PostgreSQL one.

The target is the ``default`` database, which must be PostgreSQL with the same
migrations applied as the source. Every model row is copied with its primary
key kept: about ten tables store ``owner_id = str(user.pk)`` without a foreign
key, so renumbering (``loaddata``, the API) would detach their rows from their
owners. The SQLite FTS5 tables have no model and are not copied; PostgreSQL
fills ``search_vector`` itself. The worker lease is not copied either: it
belongs to the SQLite supervisor and means nothing on PostgreSQL.

The copy runs in one target transaction (Django's PostgreSQL foreign keys are
``DEFERRABLE INITIALLY DEFERRED``, so table order does not matter) and is then
verified row by row, field by field, as Python values. ``--verify-only``
repeats the verification without copying. The command exits non-zero when a
preflight check or the verification fails.
"""

from __future__ import annotations

import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.core.management.color import no_style
from django.db import DEFAULT_DB_ALIAS, connections, models, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.recorder import MigrationRecorder
from django.db.utils import load_backend

from talktoharnesses.django.models import SearchDocument, WorkerLeaseRecord

SOURCE_ALIAS = "talktoharnesses_copy_source"
# The SQLite supervisor's lease; a PostgreSQL worker takes its own.
SKIPPED_MODELS: tuple[type[models.Model], ...] = (WorkerLeaseRecord,)
# Rows ``migrate`` creates on the target, which the copy replaces.
MIGRATE_CREATED_MODELS: tuple[type[models.Model], ...] = (ContentType, Permission)
_EXAMPLES = 5


@dataclass
class TableCheck:
    table: str
    source_rows: int
    target_rows: int
    differing: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    differing_count: int = 0
    missing_count: int = 0

    @property
    def ok(self) -> bool:
        return (
            self.source_rows == self.target_rows
            and self.differing_count == 0
            and self.missing_count == 0
        )

    def line(self) -> str:
        status = "equal" if self.ok else "MISMATCH"
        text = f"{self.table}: source={self.source_rows} target={self.target_rows} {status}"
        if self.missing_count:
            text += f"; {self.missing_count} missing on target (e.g. {', '.join(self.missing)})"
        if self.differing_count:
            text += f"; {self.differing_count} differ (e.g. {', '.join(self.differing)})"
        return text


def copied_models() -> list[type[models.Model]]:
    """Every concrete, managed model table, M2M through tables included, minus the skipped."""
    return [
        model
        for model in apps.get_models(include_auto_created=True)
        if model._meta.managed and not model._meta.proxy and model not in SKIPPED_MODELS
    ]


class Command(BaseCommand):
    help = (
        "Copy a SQLite TalkToHarnesses database into the migrated, empty PostgreSQL "
        "default database, keeping every primary key, and verify the copy."
    )

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--source", required=True, help="Path of the SQLite database to copy from."
        )
        parser.add_argument(
            "--verify-only",
            action="store_true",
            help="Compare source and target without copying.",
        )
        parser.add_argument(
            "--chunk-size",
            type=int,
            default=2000,
            help="Rows read and written per batch (default 2000).",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        source_path = Path(options["source"]).expanduser().resolve()
        chunk_size = int(options["chunk_size"])
        if chunk_size < 1:
            raise CommandError("--chunk-size must be at least 1")
        if not source_path.is_file():
            raise CommandError(f"source database {source_path} does not exist")
        target = connections[DEFAULT_DB_ALIAS]
        if target.vendor != "postgresql":
            raise CommandError(
                "the default database must be PostgreSQL (set TTH_DATABASE_URL), "
                f"not {target.vendor}"
            )
        # The debug cursor would keep every batch's SQL in memory and log it.
        with _debug_off(), _source_database(source_path) as source:
            self._preflight_migrations(source, target)
            if not options["verify_only"]:
                self._preflight_copy(source)
                started = time.monotonic()
                self._copy(chunk_size)
                self.stdout.write(f"copied in {time.monotonic() - started:.1f}s")
            started = time.monotonic()
            ok = self._verify(chunk_size)
            self.stdout.write(f"verified in {time.monotonic() - started:.1f}s")
        if not ok:
            raise CommandError("the target does not match the source")
        self.stdout.write(self.style.SUCCESS("every table equal"))

    # Preflight -------------------------------------------------------------

    def _preflight_migrations(
        self, source: BaseDatabaseWrapper, target: BaseDatabaseWrapper
    ) -> None:
        source_applied = set(MigrationRecorder(source).applied_migrations())
        target_applied = set(MigrationRecorder(target).applied_migrations())
        if source_applied != target_applied:
            only_source = sorted(f"{app}.{name}" for app, name in source_applied - target_applied)
            only_target = sorted(f"{app}.{name}" for app, name in target_applied - source_applied)
            raise CommandError(
                "source and target migrations differ: "
                f"only on source {only_source or 'none'}, only on target {only_target or 'none'}; "
                "run migrate on both with the same code"
            )

    def _preflight_copy(self, source: BaseDatabaseWrapper) -> None:
        with source.cursor() as cursor:
            cursor.execute("PRAGMA integrity_check")
            problems = [str(row[0]) for row in cursor.fetchall()]
        if problems != ["ok"]:
            raise CommandError(f"source fails PRAGMA integrity_check: {'; '.join(problems[:5])}")
        occupied = [
            model._meta.db_table
            for model in apps.get_models(include_auto_created=True)
            if model._meta.managed
            and not model._meta.proxy
            and model not in MIGRATE_CREATED_MODELS
            and model._base_manager.using(DEFAULT_DB_ALIAS).exists()
        ]
        if occupied:
            raise CommandError(
                f"target tables are not empty: {', '.join(occupied)}; "
                "copy only into a freshly migrated database"
            )

    # Copy ------------------------------------------------------------------

    def _copy(self, chunk_size: int) -> None:
        target = connections[DEFAULT_DB_ALIAS]
        every_table = sorted(
            {
                model._meta.db_table
                for model in apps.get_models(include_auto_created=True)
                if model._meta.managed and not model._meta.proxy
            }
        )
        to_copy = copied_models()
        with transaction.atomic(using=DEFAULT_DB_ALIAS), _timestamps_kept(to_copy):
            with target.cursor() as cursor:
                cursor.execute(
                    "TRUNCATE "
                    + ", ".join(target.ops.quote_name(table) for table in every_table)
                    + " CASCADE"
                )
            for model in to_copy:
                started = time.monotonic()
                rows = 0
                batch: list[models.Model] = []
                manager = model._base_manager
                for row in manager.using(SOURCE_ALIAS).order_by("pk").iterator(chunk_size):
                    batch.append(row)
                    if len(batch) >= chunk_size:
                        manager.using(DEFAULT_DB_ALIAS).bulk_create(batch, batch_size=chunk_size)
                        rows += len(batch)
                        batch = []
                if batch:
                    manager.using(DEFAULT_DB_ALIAS).bulk_create(batch, batch_size=chunk_size)
                    rows += len(batch)
                self.stdout.write(
                    f"copied {model._meta.db_table}: {rows} rows "
                    f"({time.monotonic() - started:.1f}s)"
                )
            statements = target.ops.sequence_reset_sql(no_style(), to_copy)
            with target.cursor() as cursor:
                for statement in statements:
                    cursor.execute(statement)
        for model in SKIPPED_MODELS:
            self.stdout.write(f"skipped {model._meta.db_table}")

    # Verify ----------------------------------------------------------------

    def _verify(self, chunk_size: int) -> bool:
        checks = [_compare(model, chunk_size) for model in copied_models()]
        for check in checks:
            self.stdout.write(check.line())
        search_ok = self._check_search_vectors()
        return all(check.ok for check in checks) and search_ok

    def _check_search_vectors(self) -> bool:
        table = connections[DEFAULT_DB_ALIAS].ops.quote_name(SearchDocument._meta.db_table)
        with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
            cursor.execute(
                f"SELECT count(*), "
                f"count(*) FILTER (WHERE search_vector IS DISTINCT FROM "
                f"to_tsvector('simple', coalesce(normalized_text, ''))), "
                f"count(*) FILTER (WHERE search_vector <> ''::tsvector) FROM {table}"
            )
            total, stale, indexed = cursor.fetchone()
        ok = stale == 0
        self.stdout.write(
            f"search_vector: {indexed} of {total} documents indexed, {stale} stale"
            + ("" if ok else " MISMATCH")
        )
        return ok


def _compare(model: type[models.Model], chunk_size: int) -> TableCheck:
    """Compare ``model``'s rows on both sides as Python values, in source pk chunks.

    The target is fetched by ``pk__in`` per chunk rather than in a parallel
    ordered scan, because SQLite and PostgreSQL may sort text keys differently.
    """
    manager = model._base_manager
    names = [f.attname for f in model._meta.concrete_fields]
    pk_index = names.index(model._meta.pk.attname)
    check = TableCheck(
        table=model._meta.db_table,
        source_rows=manager.using(SOURCE_ALIAS).count(),
        target_rows=manager.using(DEFAULT_DB_ALIAS).count(),
    )

    def compare(chunk: Sequence[tuple[Any, ...]]) -> None:
        keys = [row[pk_index] for row in chunk]
        target_rows = {
            row[pk_index]: row
            for row in manager.using(DEFAULT_DB_ALIAS).filter(pk__in=keys).values_list(*names)
        }
        for row in chunk:
            other = target_rows.get(row[pk_index])
            if other is None:
                check.missing_count += 1
                if len(check.missing) < _EXAMPLES:
                    check.missing.append(f"pk {row[pk_index]}")
            elif other != row:
                check.differing_count += 1
                if len(check.differing) < _EXAMPLES:
                    fields = [n for n, a, b in zip(names, row, other, strict=True) if a != b]
                    check.differing.append(f"pk {row[pk_index]} ({', '.join(fields)})")

    chunk: list[tuple[Any, ...]] = []
    for row in manager.using(SOURCE_ALIAS).order_by("pk").values_list(*names).iterator(chunk_size):
        chunk.append(row)
        if len(chunk) >= chunk_size:
            compare(chunk)
            chunk = []
    if chunk:
        compare(chunk)
    return check


@contextmanager
def _source_database(path: Path) -> Iterator[BaseDatabaseWrapper]:
    """Open ``path`` read-only as the ``SOURCE_ALIAS`` connection of this thread.

    The wrapper is handed to ``connections`` directly, not added to
    ``DATABASES``, so nothing else (``close_old_connections``, another thread)
    sees the alias, and it is gone when the block ends.
    """
    configured = connections.configure_settings(
        {
            DEFAULT_DB_ALIAS: connections.databases[DEFAULT_DB_ALIAS],
            SOURCE_ALIAS: {
                "ENGINE": "django.db.backends.sqlite3",
                # Django opens SQLite with uri=True.
                "NAME": f"file:{quote(str(path))}?mode=ro",
            },
        }
    )[SOURCE_ALIAS]
    source = load_backend(configured["ENGINE"]).DatabaseWrapper(configured, SOURCE_ALIAS)
    connections[SOURCE_ALIAS] = source
    try:
        yield source
    finally:
        source.close()
        del connections[SOURCE_ALIAS]


@contextmanager
def _timestamps_kept(model_list: Sequence[type[models.Model]]) -> Iterator[None]:
    """Stop ``auto_now``/``auto_now_add`` from overwriting copied timestamps on insert."""
    saved: list[tuple[models.DateField[Any, Any], bool, bool]] = []
    for model in model_list:
        for model_field in model._meta.concrete_fields:
            if isinstance(model_field, models.DateField) and (
                model_field.auto_now or model_field.auto_now_add
            ):
                saved.append((model_field, model_field.auto_now, model_field.auto_now_add))
                model_field.auto_now = model_field.auto_now_add = False
    try:
        yield
    finally:
        for model_field, auto_now, auto_now_add in saved:
            model_field.auto_now, model_field.auto_now_add = auto_now, auto_now_add


@contextmanager
def _debug_off() -> Iterator[None]:
    debug = settings.DEBUG
    settings.DEBUG = False
    try:
        yield
    finally:
        settings.DEBUG = debug
