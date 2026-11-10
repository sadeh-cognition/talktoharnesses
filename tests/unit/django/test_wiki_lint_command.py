"""Django management command entry for wiki_lint."""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command
from tests.unit.test_wiki_lint import write_cited_repository, write_page


def test_wiki_lint_command_accepts_valid_vault(tmp_path: Path) -> None:
    write_page(tmp_path, "Home.md", title="Home")
    out = StringIO()

    call_command("wiki_lint", root=tmp_path, stdout=out)

    assert "Wiki lint passed." in out.getvalue()


def test_wiki_lint_command_rejects_missing_root(tmp_path: Path) -> None:
    with pytest.raises(CommandError, match="wiki root is not a directory"):
        call_command("wiki_lint", root=tmp_path / "missing")


def test_wiki_lint_command_checks_test_evidence_of_the_enclosing_checkout(tmp_path: Path) -> None:
    vault = write_cited_repository(tmp_path)
    out = StringIO()

    # Outside a git checkout only the vault is linted.
    call_command("wiki_lint", root=vault, stdout=out)
    (tmp_path / ".git").mkdir()
    with pytest.raises(CommandError, match="4 issue"):
        call_command("wiki_lint", root=vault, stdout=out)
    with pytest.raises(CommandError, match="4 issue"):
        call_command("wiki_lint", root=vault, repository=tmp_path, stdout=StringIO())

    assert "missing-test: test evidence names a test no file defines: test_gone" in out.getvalue()
