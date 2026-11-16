"""Copy a SQLite TalkToHarnesses database into a migrated, empty PostgreSQL one.

The target is the ``default`` database, which must be PostgreSQL with the same
migrations applied as the source. Every model row is copied with its primary
key kept: about ten tables store ``owner_id = str(user.pk)`` without a foreign
key, so renumbering (``loaddata``, the API) would detach their rows from their
owners. The SQLite FTS5 tables have no model and are not copied; PostgreSQL
fills ``search_vector`` itself. The worker lease is not copied either: it
belongs to the SQLite supervisor and means nothing on PostgreSQL.

SQLite stores values PostgreSQL refuses: text longer than a ``CharField``'s
``max_length`` and NUL characters in text or JSON. The preflight names every
such column before anything is written. The one known case, tool names written
before ``limit_tool_name`` existed, is shortened the way new writes are
(``NORMALIZED_FIELDS``) and verified as shortened. Sequences continue after
SQLite's ``AUTOINCREMENT`` high-water mark, not after the largest key left, so
a deleted user's key, which owner-scoped rows still hold, is never reissued.

The copy runs in one target transaction (Django's PostgreSQL foreign keys are
``DEFERRABLE INITIALLY DEFERRED``, so table order does not matter) and is then
verified row by row, field by field, as Python values. ``--verify-only``
repeats the verification without copying. The command exits non-zero when a
preflight check or the verification fails.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Sequence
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
from django.db.models.fields import AutoFieldMixin
from django.db.utils import load_backend

from talktoharnesses.django.models import SearchDocument, ToolRecord, WorkerLeaseRecord
from talktoharnesses.domain.models import limit_tool_name

SOURCE_ALIAS = "talktoharnesses_copy_source"
# The SQLite supervisor's lease; a PostgreSQL worker takes its own.
SKIPPED_MODELS: tuple[type[models.Model], ...] = (WorkerLeaseRecord,)
# Rows ``migrate`` creates on the target, which the copy replaces.
MIGRATE_CREATED_MODELS: tuple[type[models.Model], ...] = (ContentType, Permission)
# Values SQLite kept that PostgreSQL refuses, changed the way the application
# now changes new writes; the verification compares the changed value.
NORMALIZED_FIELDS: dict[type[models.Model], dict[str, Callable[[Any], Any]]] = {
    ToolRecord: {"tool_name": limit_tool_name},
}
_EXAMPLES = 5
_CHAR_FIELDS = (models.CharField,)
_TEXT_FIELDS = (models.CharField, models.TextField)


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
                self._preflight_values(source)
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

    def _preflight_values(self, source: BaseDatabaseWrapper) -> None:
        """Refuse values PostgreSQL would reject, naming each column, before any write.

        One scan per table counts every check at once; examples are fetched
        only for the checks that fail.
        """
        problems: list[str] = []
        for model in copied_models():
            normalized = NORMALIZED_FIELDS.get(model, {})
            table = source.ops.quote_name(model._meta.db_table)
            pk = source.ops.quote_name(_column(model._meta.pk))
            checks: list[tuple[str, str, models.Field[Any, Any]]] = []
            for model_field in model._meta.concrete_fields:
                column = source.ops.quote_name(_column(model_field))
                if isinstance(model_field, _CHAR_FIELDS) and model_field.max_length:
                    checks.append(
                        (
                            f"length({column}) > {int(model_field.max_length)}",
                            f"longer than {model_field.max_length} characters",
                            model_field,
                        )
                    )
                if isinstance(model_field, _TEXT_FIELDS):
                    checks.append(
                        (f"instr({column}, char(0)) > 0", "with a NUL character", model_field)
                    )
                if isinstance(model_field, models.JSONField):
                    # A cheap textual match; _json_has_nul confirms each candidate.
                    checks.append(
                        (f"instr({column}, '\\u0000') > 0", "with a NUL character", model_field)
                    )
            if not checks:
                continue
            sums = ", ".join(f"coalesce(sum({condition}), 0)" for condition, _, _ in checks)
            with source.cursor() as cursor:
                cursor.execute(f"SELECT {sums} FROM {table}")
                counts = cursor.fetchone()
            for (condition, reason, model_field), count in zip(checks, counts, strict=True):
                if not count:
                    continue
                with source.cursor() as cursor:
                    if isinstance(model_field, models.JSONField):
                        column = source.ops.quote_name(_column(model_field))
                        cursor.execute(
                            f"SELECT {pk}, {column} FROM {table} WHERE {condition} ORDER BY {pk}"
                        )
                        keys = [key for key, value in cursor.fetchall() if _json_has_nul(value)]
                        count = len(keys)
                        if not count:
                            continue
                    else:
                        cursor.execute(
                            f"SELECT {pk} FROM {table} WHERE {condition} "
                            f"ORDER BY {pk} LIMIT {_EXAMPLES}"
                        )
                        keys = [key for (key,) in cursor.fetchall()]
                name = f"{model._meta.db_table}.{model_field.column}"
                examples = ", ".join(f"pk {key}" for key in keys[:_EXAMPLES])
                if model_field.attname in normalized:
                    self.stdout.write(
                        f"will shorten {count} {name} values {reason} (e.g. {examples})"
                    )
                else:
                    problems.append(f"{name}: {count} values {reason} (e.g. {examples})")
        if problems:
            raise CommandError(
                "source holds values PostgreSQL refuses: "
                + "; ".join(problems)
                + "; fix them in the source first"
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
                normalized = NORMALIZED_FIELDS.get(model, {})
                for row in manager.using(SOURCE_ALIAS).order_by("pk").iterator(chunk_size):
                    for name, normalize in normalized.items():
                        setattr(row, name, normalize(getattr(row, name)))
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
            self._raise_sequences_to_source(to_copy)
        for model in SKIPPED_MODELS:
            self.stdout.write(f"skipped {model._meta.db_table}")

    def _raise_sequences_to_source(self, model_list: Sequence[type[models.Model]]) -> None:
        """Move each sequence past SQLite's high-water mark when keys above max(pk) were used.

        ``sequence_reset_sql`` continues after the largest key left. SQLite's
        ``AUTOINCREMENT`` never reissues a deleted key, and owner-scoped rows
        hold ``owner_id = str(user.pk)`` without a foreign key, so reissuing a
        deleted user's key would hand that user's rows to a new one.
        """
        with connections[SOURCE_ALIAS].cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM sqlite_master "
                "WHERE type = 'table' AND name = 'sqlite_sequence'"
            )
            if not cursor.fetchone()[0]:
                return
            cursor.execute("SELECT name, seq FROM sqlite_sequence")
            high_water = {str(name): int(seq) for name, seq in cursor.fetchall()}
        target = connections[DEFAULT_DB_ALIAS]
        for model in model_list:
            pk = model._meta.pk
            seq = high_water.get(model._meta.db_table, 0)
            if not isinstance(pk, AutoFieldMixin):
                continue
            table = target.ops.quote_name(model._meta.db_table)
            column = target.ops.quote_name(_column(pk))
            with target.cursor() as cursor:
                cursor.execute(f"SELECT coalesce(max({column}), 0) FROM {table}")
                if seq <= cursor.fetchone()[0]:
                    continue
                cursor.execute(
                    "SELECT setval(pg_get_serial_sequence(%s, %s), %s, true)",
                    [table, _column(pk), seq],
                )
            self.stdout.write(f"sequence {model._meta.db_table}: continues after {seq}")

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
    normalizers = [
        (names.index(name), normalize)
        for name, normalize in NORMALIZED_FIELDS.get(model, {}).items()
    ]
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
        if normalizers:
            values = list(row)
            for index, normalize in normalizers:
                values[index] = normalize(values[index])
            row = tuple(values)
        chunk.append(row)
        if len(chunk) >= chunk_size:
            compare(chunk)
            chunk = []
    if chunk:
        compare(chunk)
    return check


def _column(model_field: models.Field[Any, Any]) -> str:
    column = model_field.column
    if column is None:
        raise CommandError(f"field {model_field} has no column")
    return column


def _json_has_nul(text: str | None) -> bool:
    """Whether stored JSON holds a NUL character in any key or string."""
    if text is None:
        return False

    def walk(value: Any) -> bool:
        if isinstance(value, str):
            return "\x00" in value
        if isinstance(value, dict):
            return any(walk(key) or walk(item) for key, item in value.items())
        if isinstance(value, list):
            return any(walk(item) for item in value)
        return False

    try:
        return walk(json.loads(text))
    except ValueError:
        return False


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
