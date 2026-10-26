"""The proxy container and the official HTTP client for opt-in live gates.

Every gate drives the proxy image (tests/live/external_proxy.py), never a proxy
in the test process. A gate module states what its proxy needs by defining a
``proxy_environment`` fixture: a provider login (``provider_environment``) or
the splits' echo adapters (``echo_environment``).
"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import AsyncIterator, Generator, Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.live.external_proxy import (
    HOST_GATEWAY,
    ContainerProxy,
    ProxyEnvironment,
    ProxyLayout,
    build_proxy_image,
)
from tests.live.fake_mcp import serve_fake_mcp
from tests.live.gateway_denials import GatewayDenials, describe
from tests.live.helpers import LIVE_DB_ENV, LIVE_STATE_ENV, LiveHttp
from tests.live.report import REPORTS, format_reports

# How much of the proxy's log a failed gate prints.
_LOG_TAIL = 8000


def pytest_terminal_summary(terminalreporter: Any) -> None:
    """Print every gate's step report, so a passing run shows what it proved."""
    if REPORTS:
        terminalreporter.section("live gate steps")
        for line in format_reports(REPORTS):
            terminalreporter.write_line(line)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Attach the proxy's log tail to a failed gate; the proxy ran in a container."""
    del call
    report = yield
    funcargs = getattr(item, "funcargs", {})
    proxy = funcargs.get("container_proxy")
    if report.failed and isinstance(proxy, ContainerProxy):
        source = proxy.layout.log if proxy.layout.log.exists() else "container output"
        report.sections.append((f"proxy log ({source}, tail)", proxy.logs()[-_LOG_TAIL:]))
    live = funcargs.get("live_http")
    if report.failed and isinstance(live, LiveHttp):
        # A denied endpoint often explains a failure the provider reports unclearly.
        denials = Counter(live.denials.denials())
        report.sections.append(("gateway denials", describe(denials) or "none"))
    return report


@pytest.fixture(scope="session")
def proxy_image() -> str:
    return build_proxy_image()


@pytest.fixture
def proxy_layout(tmp_path_factory: pytest.TempPathFactory) -> ProxyLayout:
    layout = ProxyLayout(Path(tmp_path_factory.mktemp("live-proxy")))
    layout.create()
    return layout


@pytest.fixture
def container_proxy(
    proxy_image: str,
    proxy_layout: ProxyLayout,
    proxy_environment: ProxyEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[ContainerProxy]:
    """The proxy container, not started yet; removed with its sandboxes afterwards."""
    # The proxy's port is on loopback: never reach it through a host proxy,
    # which httpx would use for 127.0.0.1 too.
    for name in ("NO_PROXY", "no_proxy"):
        existing = os.environ.get(name)
        monkeypatch.setenv(name, f"{existing},127.0.0.1" if existing else "127.0.0.1")
    proxy = ContainerProxy(proxy_layout, proxy_environment, image=proxy_image)
    try:
        yield proxy
    finally:
        proxy.cleanup()


@pytest.fixture
async def live_http(
    container_proxy: ContainerProxy, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[LiveHttp]:
    """Start the proxy container and yield an official client over HTTP."""
    await container_proxy.start()
    # Gates that inspect the sandbox container find it in the proxy's state.
    monkeypatch.setenv(LIVE_STATE_ENV, str(container_proxy.layout.state))
    monkeypatch.setenv(LIVE_DB_ENV, str(container_proxy.layout.db))
    async with (
        serve_fake_mcp(advertised_host=HOST_GATEWAY) as mcp,
        container_proxy.client() as client,
    ):
        health = await client.health()
        assert health["status"] == "ok"
        yield LiveHttp(
            client=client,
            workspace=container_proxy.layout.workspace,
            mcp=mcp,
            denials=GatewayDenials(container_proxy.layout.state),
        )
