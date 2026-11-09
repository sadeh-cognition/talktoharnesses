"""Path normalization edge cases for approval matching."""

from __future__ import annotations

from pathlib import Path

import pytest

from talktoharnesses.domain import normalize_approval_path


def test_relative_path_requires_working_directory() -> None:
    with pytest.raises(ValueError, match="working_directory"):
        normalize_approval_path("rel.txt")


def test_symlink_components_resolved(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks not supported")
    f = real / "a.txt"
    f.write_text("x")
    via_link = normalize_approval_path(str(link / "a.txt"))
    assert Path(via_link) == f.resolve()
