"""Core package import smoke tests (no Django required)."""

from __future__ import annotations

from importlib import metadata, resources


def test_version() -> None:
    import talktoharnesses

    assert talktoharnesses.__version__ == metadata.version("talktoharnesses")


def test_py_typed_present() -> None:
    root = resources.files("talktoharnesses")
    assert (root / "py.typed").is_file()
