"""Ensure Django model state matches committed migrations."""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command

import talktoharnesses.django.migrations as migrations_package

# Every migration ever committed, in order. A database may have applied any of
# them, and Django silently ignores an applied migration that is missing on
# disk, so a migration is reversed by a new one, never deleted or renamed:
# cd81820 deleted 0007 together with its field, makemigrations --check still
# passed, and every policy save failed on databases that had applied it.
# Append a new migration here when you add it.
COMMITTED_MIGRATIONS = (
    "0001_initial",
    "0002_usagerecordrow_currency",
    "0003_sandboxrecord",
    "0004_project_sandbox_policies",
    "0005_normalize_harness_modes",
    "0006_binding_session_model",
    "0007_policy_companion_directories",
    "0008_remove_policy_companion_directories",
    "0009_model_calls",
    "0010_turn_copied",
    "0011_message_order_index",
    "0012_command_claim_index",
    "0013_conversation_worker_index",
    "0014_provider_login_permission",
    "0015_query_efficiency_indexes",
)


@pytest.mark.django_db
def test_no_migration_drift() -> None:
    out = StringIO()
    # Raises SystemExit / CommandError when unapplied model changes exist.
    call_command("makemigrations", "talktoharnesses", check=True, dry_run=True, stdout=out)


def test_committed_migrations_are_never_deleted() -> None:
    directory = Path(migrations_package.__file__).parent
    on_disk = tuple(sorted(path.stem for path in directory.glob("[0-9]*.py")))
    assert on_disk == COMMITTED_MIGRATIONS, (
        "Reverse a committed migration with a new one instead of deleting or renaming it; "
        "append a new migration to COMMITTED_MIGRATIONS."
    )
