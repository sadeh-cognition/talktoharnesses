from __future__ import annotations

from pathlib import Path

import pytest

from talktoharnesses.wiki_lint import lint_wiki


def write_page(
    root: Path,
    relative_path: str,
    *,
    title: str,
    page_type: str = "map",
    status: str = "maintained",
    body: str = "",
) -> None:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    commit = "verified_against_commit: abc1234\n" if status == "implemented" else ""
    path.write_text(
        "\n".join(
            (
                "---",
                f"type: {page_type}",
                f"title: {title}",
                f"status: {status}",
                "audiences:",
                "  - developer",
                "tags:",
                f"  - type/{page_type}",
                "last_verified: 2026-07-11",
                commit.rstrip(),
                "---",
                "",
                f"# {title}",
                "",
                body,
            )
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("relative_path", "page_type", "status"),
    (
        ("wiki/capabilities/example.md", "capability", "implemented"),
        ("wiki/concept.md", "concept", "maintained"),
        ("wiki/entity.md", "entity", "maintained"),
        ("wiki/source.md", "source", "maintained"),
    ),
    ids=("nested-implemented-capability", "concept", "entity", "source"),
)
def test_lint_wiki_accepts_linked_pages_with_valid_metadata(
    tmp_path: Path, relative_path: str, page_type: str, status: str
) -> None:
    write_page(tmp_path, "Home.md", title="Home", body=f"[Page]({relative_path})")
    home = "../" * relative_path.count("/") + "Home.md"
    write_page(
        tmp_path,
        relative_path,
        title=f"Example {page_type.title()}",
        page_type=page_type,
        status=status,
        body=f"[Home]({home})",
    )

    assert lint_wiki(tmp_path) == []


def test_lint_wiki_reports_broken_links_and_orphans(tmp_path: Path) -> None:
    write_page(tmp_path, "Home.md", title="Home", body="[Missing](wiki/missing.md)")
    write_page(tmp_path, "wiki/orphan.md", title="Orphan")

    issues = lint_wiki(tmp_path)

    assert {(issue.path, issue.code) for issue in issues} == {
        ("Home.md", "broken-link"),
        ("wiki/orphan.md", "orphan"),
    }


def test_lint_wiki_enforces_requirement_sections(tmp_path: Path) -> None:
    write_page(
        tmp_path,
        "Home.md",
        title="Home",
        body="[Requirement](wiki/requirements/example.md)",
    )
    write_page(
        tmp_path,
        "wiki/requirements/example.md",
        title="Example Requirement",
        page_type="requirement",
        status="implemented",
        body="## Intent\n\nDo the thing.\n\n[Home](../../Home.md)",
    )

    issues = lint_wiki(tmp_path)

    missing_sections = {issue.message for issue in issues if issue.code == "requirement-section"}
    assert missing_sections == {
        "missing section: Current behavior",
        "missing section: Gap",
        "missing section: Acceptance criteria",
        "missing section: Implementation evidence",
        "missing section: Test evidence",
        "missing section: Related",
    }


def write_cited_repository(repository: Path) -> Path:
    tests = repository / "tests"
    tests.mkdir(parents=True)
    (tests / "test_kept.py").write_text(
        "def test_kept():\n    pass\n\n\nclass TestGroup:\n    async def test_async_kept(self):\n"
        "        pass\n"
    )
    # Tests under hidden and dependency directories are not the repository's.
    (repository / ".venv").mkdir()
    (repository / ".venv" / "test_vendored.py").write_text("def test_vendored():\n    pass\n")
    vault = repository / "llm-wiki"
    write_page(vault, "Home.md", title="Home", body="[Requirement](wiki/requirements/example.md)")
    write_page(
        vault,
        "wiki/requirements/example.md",
        title="Example Requirement",
        page_type="requirement",
        status="implemented",
        body="\n\n".join(
            (
                "## Intent\n\n`test_cited_outside_the_evidence` is not checked.",
                "## Current behavior",
                "## Gap",
                "## Acceptance criteria",
                "## Implementation evidence\n\n- `src/missing.py`",
                "## Test evidence\n\n"
                "- `tests/test_kept.py` (`test_kept`, `test_async_kept`, `test_gone`)\n"
                "- `tests/test_removed.py`, `test_command_check.py` in both splits\n"
                "- `tests/test_kept.py::test_also_gone`, `test_kept[case]`, `test_vendored`",
                "## Related\n\n[Home](../../Home.md)",
            )
        ),
    )
    return vault


def test_lint_wiki_reports_test_evidence_the_repository_no_longer_has(tmp_path: Path) -> None:
    vault = write_cited_repository(tmp_path)

    issues = lint_wiki(vault, tmp_path)

    assert [(issue.code, issue.message) for issue in issues] == [
        ("missing-test", "test evidence names a test no file defines: test_gone"),
        ("missing-test", "test evidence names a test no file defines: test_vendored"),
        (
            "missing-test",
            "test evidence names a test not defined in tests/test_kept.py: test_also_gone",
        ),
        ("missing-test-file", "test evidence names a missing file: tests/test_removed.py"),
    ]
    # Without a repository the vault is linted on its own.
    assert lint_wiki(vault) == []


def test_file_qualified_citations_preserve_class_and_source_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from talktoharnesses import wiki_lint

    vault = write_cited_repository(tmp_path)
    (tmp_path / "tests/test_elsewhere.py").write_text("def test_elsewhere():\n    pass\n")
    page = vault / "wiki/requirements/example.md"
    content = page.read_text()
    start, end = content.index("## Test evidence"), content.index("## Related")
    page.write_text(
        content[:start]
        + "## Test evidence\n\n"
        + "\n".join(
            f"- `{citation}`"
            for citation in (
                "tests/test_kept.py::test_kept[case]",
                "tests/test_kept.py::TestGroup::test_async_kept[case]",
                "tests/test_kept.py::test_elsewhere",
                "tests/test_kept.py::TestMissing::test_async_kept",
                "tests/test_kept.py::TestGroup::test_missing[case]",
            )
        )
        + "\n\n"
        + content[end:]
    )

    def no_repository_scan(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("file-qualified evidence must not scan the repository")

    monkeypatch.setattr(wiki_lint.os, "walk", no_repository_scan)
    issues = lint_wiki(vault, tmp_path)
    assert len(issues) == 3
    assert all(issue.code == "missing-test" for issue in issues)
    assert {issue.message.rsplit(": ", 1)[1] for issue in issues} == {
        "test_elsewhere",
        "TestMissing::test_async_kept",
        "TestGroup::test_missing[case]",
    }


def test_bare_qualified_and_parameterized_citations_validate_missing_nodes(tmp_path: Path) -> None:
    vault = write_cited_repository(tmp_path)
    page = vault / "wiki/requirements/example.md"
    content = page.read_text()
    start, end = content.index("## Test evidence"), content.index("## Related")
    page.write_text(
        content[:start] + "## Test evidence\n\n"
        "`TestGroup::test_async_kept[value]`, `test_kept[case]`, "
        "`TestMissing::test_missing`, `test_missing[param]`\n\n" + content[end:]
    )
    issues = lint_wiki(vault, tmp_path)
    assert {issue.message.rsplit(": ", 1)[1] for issue in issues} == {
        "TestMissing::test_missing",
        "test_missing[param]",
    }


def _cite(vault: Path, citations: list[str]) -> None:
    page = vault / "wiki/requirements/example.md"
    content = page.read_text()
    start, end = content.index("## Test evidence"), content.index("## Related")
    page.write_text(
        content[:start]
        + "## Test evidence\n\n"
        + "\n".join(f"- `{citation}`" for citation in citations)
        + "\n\n"
        + content[end:]
    )


@pytest.mark.parametrize("scope", ["module", "class"])
@pytest.mark.parametrize(
    "container",
    [
        "if True:",
        "try:",
        "with context():",
        "for item in ():",
        "while False:",
        "match value:",
    ],
)
def test_control_flow_preserves_cited_definition_ownership(
    tmp_path: Path, scope: str, container: str
) -> None:
    from textwrap import indent

    vault = write_cited_repository(tmp_path)
    definition = "async def test_guarded():\n    pass\n"
    if container == "match value:":
        body = container + "\n    case _:\n" + indent(definition, "        ")
    else:
        body = container + "\n" + indent(definition, "    ")
        if container == "try:":
            body += "except Exception:\n    pass\n"
    qualified = "test_guarded"
    if scope == "class":
        body = "class TestGuarded:\n" + indent(body, "    ")
        qualified = "TestGuarded::test_guarded"
    # A test-looking local function is never evidence for its surrounding scope.
    body += "def helper():\n    def test_local():\n        pass\n"
    (tmp_path / "tests/test_guarded.py").write_text(body)
    _cite(vault, ["test_guarded", qualified, f"tests/test_guarded.py::{qualified}[case]"])
    assert lint_wiki(vault, tmp_path) == []
    _cite(vault, ["test_local", "tests/test_guarded.py::test_local"])
    assert [issue.code for issue in lint_wiki(vault, tmp_path)] == ["missing-test", "missing-test"]


@pytest.mark.parametrize(
    "suffix",
    [
        "TestMissing::test_missing[case",
        "TestMissing:::test_missing",
        "",
        "::test_kept",
        "test_kept[case]tail",
    ],
)
def test_explicit_malformed_test_references_are_diagnostics(tmp_path: Path, suffix: str) -> None:
    vault = write_cited_repository(tmp_path)
    _cite(
        vault,
        [
            f"tests/test_kept.py::{suffix}",
            "tests/test_kept.py",
            "test_command_check.py",
            "unrelated::span",
        ],
    )
    issues = lint_wiki(vault, tmp_path)
    assert len(issues) == 1
    assert issues[0].code == "invalid-test-reference"
