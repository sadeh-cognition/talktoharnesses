"""Fixtures for gates that run the proxy out of process (see tests/live/external_proxy.py)."""

from __future__ import annotations

import os
import subprocess
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from tests.live.external_proxy import (
    REPO_ROOT,
    ContainerProxy,
    ProxyLayout,
    SubprocessProxy,
    echo_environment,
)

from talktoharnesses.domain.enums import HarnessKind

PROXY_IMAGE_ENV = "TALKTOHARNESSES_PROXY_IMAGE"
_BUILT_PROXY_IMAGE = "tth-proxy:live-test"


@pytest.fixture(autouse=True)
def enable_sqlite_wal() -> None:
    """These gates own no test database: the proxy under test keeps its own."""


@pytest.fixture(scope="session")
def echo_split_image() -> None:
    """Build tth-claude so its echo adapter knows the delay directive.

    The proxy only builds a missing image, so a stale ``latest`` would boot an
    echo adapter that completes at once. Bake reuses its cache when nothing
    changed.
    """
    subprocess.run(
        ["deploy/build-splits.sh", os.environ.get("TTH_SANDBOX_IMAGE_TAG", "latest"), "claude"],
        cwd=REPO_ROOT,
        check=True,
    )


@pytest.fixture(scope="session")
def proxy_image() -> str:
    """The proxy image: ``TALKTOHARNESSES_PROXY_IMAGE``, else built from this tree."""
    image = os.environ.get(PROXY_IMAGE_ENV)
    if image:
        return image
    subprocess.run(
        ["docker", "buildx", "bake", "--load", "proxy"],
        cwd=REPO_ROOT,
        env={**os.environ, "TAG": _BUILT_PROXY_IMAGE.partition(":")[2]},
        check=True,
    )
    return _BUILT_PROXY_IMAGE


@pytest.fixture
def proxy_layout(tmp_path_factory: pytest.TempPathFactory) -> ProxyLayout:
    layout = ProxyLayout(Path(tmp_path_factory.mktemp("external-proxy")))
    layout.create()
    return layout


@pytest.fixture
async def subprocess_proxy(
    echo_split_image: None, proxy_layout: ProxyLayout
) -> AsyncIterator[SubprocessProxy]:
    del echo_split_image
    proxy = SubprocessProxy(proxy_layout, echo_environment(proxy_layout, HarnessKind.CLAUDE))
    try:
        await proxy.start()
        yield proxy
    finally:
        proxy.cleanup()


@pytest.fixture
def container_proxy(
    echo_split_image: None, proxy_image: str, proxy_layout: ProxyLayout
) -> Iterator[ContainerProxy]:
    del echo_split_image
    if not os.environ.get("DOCKER_HOST", "unix://").startswith("unix://"):
        pytest.fail("the containerized proxy needs a local Docker socket to mount")
    proxy = ContainerProxy(
        proxy_layout, echo_environment(proxy_layout, HarnessKind.CLAUDE), image=proxy_image
    )
    try:
        yield proxy
    finally:
        proxy.cleanup()
