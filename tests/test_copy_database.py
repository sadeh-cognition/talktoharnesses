"""``talktoharnesses_copy_database``: SQLite to PostgreSQL with every key kept.

The copy cases need the PostgreSQL lane (``scripts/ci/run.sh postgres``); the
test database is the target. The source is built in a subprocess through the
SQLite stack (``tests/copy_database_source.py``), the way production wrote it.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import subprocess
import sys
from io import StringIO
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections
from django.utils.connection import ConnectionDoesNotExist
from tests.copy_database_source import LONG_TOOL_NAME, PAST, SEARCH_WORD

from talktoharnesses.django.management.commands.talktoharnesses_copy_database import (
    SOURCE_ALIAS,
)
from talktoharnesses.django.models import (
    ApiToken,
    ConversationAggregate,
    ConversationEventRecord,
    SandboxPolicyRecord,
    SandboxPolicyRevisionRecord,
    ToolRecord,
    WorkerLeaseRecord,
)
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.domain.models import limit_tool_name

REPO_ROOT = Path(__file__).resolve().parents[1]

postgres_only = pytest.mark.skipif(
    connection.vendor != "postgresql", reason="the copy target must be PostgreSQL"
)


@pytest.fixture(scope="module")
def built_source(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, Any]]:
    """One source per module: building it migrates a SQLite file in a subprocess."""
    path = tmp_path_factory.mktemp("copy-source") / "db.sqlite3"
    result = subprocess.run(
        [sys.executable, "-m", "tests.copy_database_source", str(path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return path, json.loads(result.stdout.strip().splitlines()[-1])


@pytest.fixture
def source(built_source: tuple[Path, dict[str, Any]], tmp_path: Path) -> Path:
    """This test's own copy of the module's source, which it may change."""
    path = tmp_path / "db.sqlite3"
    shutil.copyfile(built_source[0], path)
    return path


@pytest.fixture
def expected(built_source: tuple[Path, dict[str, Any]]) -> dict[str, Any]:
    return built_source[1]


def _copy(source: Path, *extra: str) -> str:
    out = StringIO()
    try:
        call_command("talktoharnesses_copy_database", "--source", str(source), *extra, stdout=out)
    except CommandError as exc:
        raise CommandError(f"{exc}\n{out.getvalue()}") from exc
    return out.getvalue()


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_copy_keeps_keys_resets_sequences_and_skips_the_lease(
    source: Path, expected: dict[str, Any]
) -> None:
    output = _copy(source)

    assert "every table equal" in output
    assert "skipped talktoharnesses_worker_lease" in output
    assert "MISMATCH" not in output
    with pytest.raises(ConnectionDoesNotExist):
        connections[SOURCE_ALIAS]
    user_pks = sorted(get_user_model().objects.values_list("pk", flat=True))
    assert user_pks == expected["user_pks"]
    assert len(user_pks) == 3 and user_pks != [1, 2, 3]
    assert ApiToken.objects.get().pk == int(expected["owner_id"])
    conversation = ConversationAggregate.objects.get(pk=UUID(expected["conversation_id"]))
    assert conversation.owner_id == expected["owner_id"]
    assert ConversationEventRecord.objects.filter(conversation=conversation).exists()
    assert not WorkerLeaseRecord.objects.exists()
    # auto_now_add did not restamp the copied revisions.
    assert set(SandboxPolicyRevisionRecord.objects.values_list("created_at", flat=True)) == {PAST}
    # The tool name SQLite kept past varchar(255) is shortened as new writes are.
    assert "will shorten 1 talktoharnesses_tool.tool_name values longer than 255" in output
    tool = ToolRecord.objects.get(pk=UUID(expected["tool_id"]))
    assert tool.tool_name == limit_tool_name(LONG_TOOL_NAME)
    assert len(tool.tool_name) == 255

    # A deleted user's key above the largest one left is not reissued.
    assert expected["deleted_user_pk"] > max(user_pks)
    new_user = User.objects.create_user("after-copy", password="x")
    assert new_user.pk == expected["deleted_user_pk"] + 1

    # The revision sequence continues after the copied keys.
    added = SandboxPolicyRevisionRecord.objects.create(
        policy=SandboxPolicyRecord.objects.get(pk=UUID(expected["policy_id"])),
        revision=3,
        rules={},
    )
    assert added.pk == max(expected["revision_pks"]) + 1

    hits = asyncio.run(DjangoPersistence().search_conversations(expected["owner_id"], SEARCH_WORD))
    assert [hit.conversation.id for hit in hits.items] == [conversation.pk]


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_verify_only_detects_a_changed_row(source: Path, expected: dict[str, Any]) -> None:
    _copy(source)
    assert "every table equal" in _copy(source, "--verify-only")

    get_user_model().objects.filter(pk=int(expected["owner_id"])).update(first_name="changed")

    with pytest.raises(CommandError, match="does not match") as raised:
        _copy(source, "--verify-only")
    report = str(raised.value)
    assert f"auth_user: source=3 target=3 MISMATCH; 1 differ (e.g. pk {expected['owner_id']} " in (
        report
    )
    assert "(first_name)" in report


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_refuses_values_postgres_rejects_before_writing(
    source: Path, expected: dict[str, Any]
) -> None:
    tool_id = UUID(expected["tool_id"]).hex
    with sqlite3.connect(source) as db:
        db.execute(
            "UPDATE talktoharnesses_tool SET outcome = ?, output_tail = ?, paths = ? "
            "WHERE tool_id = ?",
            ["o" * 40, "before\x00after", json.dumps(["a\x00b"]), tool_id],
        )
    db.close()

    with pytest.raises(CommandError, match="values PostgreSQL refuses") as raised:
        _copy(source)
    report = str(raised.value)
    assert "talktoharnesses_tool.outcome: 1 values longer than 32 characters" in report
    assert "talktoharnesses_tool.output_tail: 1 values with a NUL character" in report
    assert "talktoharnesses_tool.paths: 1 values with a NUL character" in report
    assert "tool_name" not in report.split("\n")[0]
    assert not get_user_model().objects.exists()


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_refuses_a_target_that_is_not_empty(source: Path) -> None:
    _copy(source)

    with pytest.raises(CommandError, match="target tables are not empty: .*auth_user"):
        _copy(source)


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_refuses_a_source_with_other_migrations(source: Path) -> None:
    with sqlite3.connect(source) as db:
        db.execute(
            "INSERT INTO django_migrations (app, name, applied) "
            "VALUES ('talktoharnesses', '9999_future', '2026-11-15')"
        )
    db.close()

    with pytest.raises(CommandError, match=r"only on source \['talktoharnesses.9999_future'\]"):
        _copy(source)
    assert not get_user_model().objects.exists()


@pytest.mark.django_db
def test_refuses_a_target_that_is_not_postgres(tmp_path: Path) -> None:
    if connection.vendor == "postgresql":
        pytest.skip("the default database is PostgreSQL")
    source = tmp_path / "db.sqlite3"
    sqlite3.connect(source).close()

    with pytest.raises(CommandError, match="must be PostgreSQL .* not sqlite"):
        _copy(source)


def test_refuses_a_missing_source(tmp_path: Path) -> None:
    with pytest.raises(CommandError, match="does not exist"):
        _copy(tmp_path / "missing.sqlite3")
