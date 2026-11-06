"""0008 drops the column 0007 added, so a database that applied 0007 saves
policies again.

0007 was deleted rather than reversed when companion Git directories became
derived, and databases that had applied it kept a NOT NULL
``companion_directories`` column the model no longer writes: every policy save
failed with an IntegrityError.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from django.db import IntegrityError, connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from tests.sandbox_policy_fixtures import git_repo, save_policy

from talktoharnesses.django.sandbox_policies import DjangoSandboxPolicyStore

APP = "talktoharnesses"
WITH_COLUMN = (APP, "0007_policy_companion_directories")
WITHOUT_COLUMN = (APP, "0008_remove_policy_companion_directories")
TABLE = "talktoharnesses_sandbox_policy_revision"


def _migrate(target: tuple[str, str]) -> None:
    MigrationExecutor(connection).migrate([target])


def _columns() -> list[str]:
    with connection.cursor() as cursor:
        return [
            column.name for column in connection.introspection.get_table_description(cursor, TABLE)
        ]


def _save_revision(loader: MigrationLoader, models_at: tuple[str, str], **fields: Any) -> Any:
    """Saves revision 1 of a new policy through the models as of ``models_at``,
    not the current ones, so a later migration of these tables cannot break
    the writes this test makes at the 0007 and 0008 schemas."""
    apps = loader.project_state([models_at]).apps
    policy = apps.get_model(APP, "SandboxPolicyRecord").objects.create(
        id=uuid4(), owner_id="owner", latest_revision=1
    )
    apps.get_model(APP, "SandboxPolicyRevisionRecord").objects.create(
        policy=policy,
        revision=1,
        rules={"project_root": "/project"},
        repository_directory="/project/.git",
        **fields,
    )
    return policy


@pytest.fixture
def at_0007(transactional_db: None) -> Iterator[MigrationLoader]:
    """The schema of a database that applied 0007; the latest one afterwards.

    Migrating changes the schema, which a test transaction cannot hold, hence
    ``transactional_db``."""
    loader = MigrationLoader(connection)
    leaf = loader.graph.leaf_nodes(APP)[0]
    try:
        _migrate(WITH_COLUMN)
        yield loader
    finally:
        _migrate(leaf)


def test_a_database_that_applied_0007_saves_policies_after_0008(
    at_0007: MigrationLoader, tmp_path: Path
) -> None:
    assert "companion_directories" in _columns()
    kept = _save_revision(at_0007, WITH_COLUMN, companion_directories={"/sdk": "/sdk/.git"})
    # The models without the column, against the schema with it: the reported failure.
    with pytest.raises(IntegrityError, match="companion_directories"):
        _save_revision(at_0007, WITHOUT_COLUMN)

    _migrate(WITHOUT_COLUMN)

    assert "companion_directories" not in _columns()
    apps = at_0007.project_state([WITHOUT_COLUMN]).apps
    revision = apps.get_model(APP, "SandboxPolicyRevisionRecord").objects.get(
        policy_id=kept.id, revision=1
    )
    assert revision.rules == {"project_root": "/project"}
    assert revision.repository_directory == "/project/.git"
    _save_revision(at_0007, WITHOUT_COLUMN)

    # The current store, at the latest schema.
    _migrate(at_0007.graph.leaf_nodes(APP)[0])
    saved = async_to_sync(save_policy)(git_repo(tmp_path / "project"))
    assert DjangoSandboxPolicyStore().resolve_sync(saved.ref.id, saved.ref.revision) == saved
