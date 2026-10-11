"""Remote unit tests behave the same in a container (a devcontainer, a CI runner) as on a host."""

from __future__ import annotations

from pathlib import Path

import pytest

from talktoharnesses.remote import host_paths


@pytest.fixture(autouse=True)
def not_in_a_container(monkeypatch: pytest.MonkeyPatch) -> None:
    """Managers built without a resolver never inspect the runner's own container."""

    def in_container(root: Path = Path("/")) -> bool:
        return False

    monkeypatch.setattr(host_paths, "in_container", in_container)
