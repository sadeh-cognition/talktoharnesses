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
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from django.db import IntegrityError, connection
from django.db.migrations.executor import MigrationExecutor
from tests.sandbox_policy_fixtures import git_repo, save_policy

from talktoharnesses.django.models import SandboxPolicyRevisionRecord

APP = "talktoharnesses"
WITH_COLUMN = (APP, "0007_policy_companion_directories")
WITHOUT_COLUMN = (APP, "0008_remove_policy_companion_directories")
TABLE = "talktoharnesses_sandbox_policy_revision"


def _migrate(target: tuple[str, str]) -> MigrationExecutor:
    executor = MigrationExecutor(connection)
    executor.migrate([target])
    return MigrationExecutor(connection)


def _columns() -> list[str]:
    with connection.cursor() as cursor:
        return [
            column.name for column in connection.introspection.get_table_description(cursor, TABLE)
        ]


@pytest.fixture
def at_0007() -> Iterator[MigrationExecutor]:
    """The schema of a database that applied 0007; the latest one afterwards."""
    executor = _migrate(WITH_COLUMN)
    try:
        yield executor
    finally:
        _migrate(executor.loader.graph.leaf_nodes(APP)[0])


@pytest.mark.django_db(transaction=True)
def test_a_database_that_applied_0007_saves_policies_after_0008(
    at_0007: MigrationExecutor, tmp_path: Path
) -> None:
    assert "companion_directories" in _columns()
    historical = at_0007.loader.project_state([WITH_COLUMN]).apps
    policy = historical.get_model(APP, "SandboxPolicyRecord").objects.create(
        id=uuid4(), owner_id="owner", latest_revision=1
    )
    historical.get_model(APP, "SandboxPolicyRevisionRecord").objects.create(
        policy=policy,
        revision=1,
        rules={"project_root": "/project"},
        repository_directory="/project/.git",
        companion_directories={"/sdk": "/sdk/.git"},
    )
    with pytest.raises(IntegrityError, match="companion_directories"):
        async_to_sync(save_policy)(git_repo(tmp_path / "refused"))

    _migrate(WITHOUT_COLUMN)

    assert "companion_directories" not in _columns()
    kept = SandboxPolicyRevisionRecord.objects.get(policy_id=policy.id, revision=1)
    assert kept.rules == {"project_root": "/project"}
    assert kept.repository_directory == "/project/.git"
    saved = async_to_sync(save_policy)(git_repo(tmp_path / "project"))
    assert saved.ref.revision == 1
