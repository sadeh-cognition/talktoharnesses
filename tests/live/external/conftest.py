"""Fixtures for the gates that crash and restart the proxy container."""

from __future__ import annotations

import os
import subprocess

import pytest
from tests.live.external_proxy import REPO_ROOT, ProxyEnvironment, ProxyLayout, echo_environment

from talktoharnesses.domain.enums import HarnessKind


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


@pytest.fixture
def proxy_environment(echo_split_image: None, proxy_layout: ProxyLayout) -> ProxyEnvironment:
    del echo_split_image
    return echo_environment(proxy_layout, HarnessKind.CLAUDE)
