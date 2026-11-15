"""The host relay that forwards a policy's local services into its sandboxes."""

import asyncio
import logging
import os
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest
from tth_types.sandbox import LocalService, SandboxPolicy, SandboxPolicyRef, SandboxPolicyRevision

from talktoharnesses.remote import host_paths, service_relay
from talktoharnesses.remote.docker_ops import rewrite_loopback_host, rewrite_loopback_url
from talktoharnesses.remote.service_relay import (
    ensure_service_relay,
    service_socket_path,
    stop_service_relay,
)

# Not 127.0.0.1: under WSL's mirrored networking a closed port there hangs
# instead of refusing.
UPSTREAM = "127.0.0.2"


@pytest.fixture(autouse=True)
def no_relays(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_relay, "_relays", {})


def _revision(*services: LocalService) -> SandboxPolicyRevision:
    return SandboxPolicyRevision(
        ref=SandboxPolicyRef(id=uuid4(), revision=1),
        policy=SandboxPolicy(project_root="/project", local_services=services),
    )


@pytest.fixture
async def echo() -> AsyncIterator[int]:
    """A TCP service that answers what it read once the client half-closes."""

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"echo:" + await reader.read())
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, UPSTREAM, 0)
    async with server:
        yield server.sockets[0].getsockname()[1]


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind((UPSTREAM, 0))
        return probe.getsockname()[1]


async def _exchange(state: Path, name: str, payload: bytes) -> bytes:
    # Sandbox state paths can exceed the Unix socket address limit.
    directory = os.open(service_socket_path(state, name).parent, os.O_RDONLY)
    try:
        reader, writer = await asyncio.open_unix_connection(
            f"/proc/self/fd/{directory}/{name}.sock"
        )
    finally:
        os.close(directory)
    writer.write(payload)
    writer.write_eof()
    try:
        return await asyncio.wait_for(reader.read(), 5)
    except (BrokenPipeError, ConnectionResetError):
        # The relay closed the connection before the payload was flushed: the
        # same answer as reading nothing, and what a refused connection gets.
        return b""
    finally:
        writer.close()


async def test_relay_pipes_both_ways_to_the_service(tmp_path: Path, echo: int) -> None:
    state = tmp_path / ("s" * 90)
    state.mkdir()
    revision = _revision(LocalService(name="pg", host=UPSTREAM, port=echo))
    await asyncio.to_thread(ensure_service_relay, state, revision)
    relay = service_relay._relays[state.resolve()]
    await asyncio.to_thread(ensure_service_relay, state, revision)
    assert service_relay._relays[state.resolve()] is relay

    socket_path = service_socket_path(state, "pg")
    assert socket_path == state / "services" / "pg.sock"
    assert socket_path.stat().st_mode & 0o777 == 0o600
    assert socket_path.parent.stat().st_mode & 0o777 == 0o700
    assert await _exchange(state, "pg", b"SELECT 1") == b"echo:SELECT 1"
    # Each connection gets its own upstream connection.
    assert await _exchange(state, "pg", b"again") == b"echo:again"

    await asyncio.to_thread(stop_service_relay, state)
    assert not relay.thread.is_alive()
    assert not socket_path.parent.exists()
    assert service_relay._relays == {}


async def test_a_relay_serves_when_its_bind_descriptor_was_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, echo: int
) -> None:
    """A long path binds through a directory descriptor closed before the relay
    serves; a file opened in between takes its number, so the socket's address
    no longer names a directory. Before, Python 3.13 failed to start the relay."""
    state = tmp_path / ("s" * 90)
    state.mkdir()
    held: list[int] = []
    bind = service_relay.bind_unix_socket

    def bind_then_reuse(path: Path) -> socket.socket:
        sock = bind(path)
        held.append(os.open(tmp_path / "reused", os.O_RDWR | os.O_CREAT))
        assert sock.getsockname().startswith(f"/proc/self/fd/{held[0]}/")
        return sock

    monkeypatch.setattr(service_relay, "bind_unix_socket", bind_then_reuse)
    revision = _revision(LocalService(name="pg", host=UPSTREAM, port=echo))
    try:
        await asyncio.to_thread(ensure_service_relay, state, revision)
        assert await _exchange(state, "pg", b"SELECT 1") == b"echo:SELECT 1"
        await asyncio.to_thread(stop_service_relay, state)
        assert not service_socket_path(state, "pg").exists()
    finally:
        for descriptor in held:
            os.close(descriptor)


async def test_changed_services_replace_the_relay(tmp_path: Path, echo: int) -> None:
    await asyncio.to_thread(
        ensure_service_relay, tmp_path, _revision(LocalService(name="pg", host=UPSTREAM, port=echo))
    )
    first = service_relay._relays[tmp_path.resolve()]
    await asyncio.to_thread(
        ensure_service_relay,
        tmp_path,
        _revision(LocalService(name="cache", host=UPSTREAM, port=echo)),
    )
    assert not first.thread.is_alive()
    assert not service_socket_path(tmp_path, "pg").exists()
    assert await _exchange(tmp_path, "cache", b"get") == b"echo:get"
    # A policy without services keeps no relay and no socket.
    await asyncio.to_thread(ensure_service_relay, tmp_path, _revision())
    assert service_relay._relays == {}
    assert not (tmp_path / "services").exists()
    await asyncio.to_thread(stop_service_relay, tmp_path)


async def test_an_unreachable_service_closes_the_connection(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    port = _closed_port()
    revision = _revision(LocalService(name="pg", host=UPSTREAM, port=port))
    await asyncio.to_thread(ensure_service_relay, tmp_path, revision)
    try:
        with caplog.at_level(logging.WARNING, logger=service_relay.__name__):
            assert await _exchange(tmp_path, "pg", b"password=secret") == b""
    finally:
        await asyncio.to_thread(stop_service_relay, tmp_path)
    [record] = [r for r in caplog.records if r.name == service_relay.__name__]
    assert record.getMessage() == (
        f"local_service_unavailable policy={revision.ref.id} service=pg upstream={UPSTREAM}:{port}"
    )
    assert "secret" not in caplog.text


async def test_a_proxy_in_a_container_reaches_loopback_services_through_its_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, echo: int
) -> None:
    # Stand-in for host.docker.internal: the echo service is only there.
    monkeypatch.setattr(host_paths, "in_container", lambda: True)
    monkeypatch.setattr(service_relay, "HOST_GATEWAY_ALIAS", UPSTREAM)
    revision = _revision(LocalService(name="pg", host="localhost", port=echo))
    await asyncio.to_thread(ensure_service_relay, tmp_path, revision)
    try:
        assert await _exchange(tmp_path, "pg", b"hello") == b"echo:hello"
    finally:
        await asyncio.to_thread(stop_service_relay, tmp_path)


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("localhost", "host.docker.internal"),
        ("LOCALHOST", "host.docker.internal"),
        ("127.0.0.1", "host.docker.internal"),
        ("127.0.0.5", "host.docker.internal"),
        ("::1", "host.docker.internal"),
        # Unspecified and IPv4-mapped addresses connect locally too.
        ("0.0.0.0", "host.docker.internal"),
        ("::", "host.docker.internal"),
        ("::ffff:127.0.0.1", "host.docker.internal"),
        ("::ffff:10.0.0.5", "::ffff:10.0.0.5"),
        ("db", "db"),
        ("10.0.0.5", "10.0.0.5"),
    ],
)
def test_loopback_hosts_are_rewritten(host: str, expected: str) -> None:
    assert rewrite_loopback_host(host, "host.docker.internal") == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.2:9000/mcp", "http://host.docker.internal:9000/mcp"),
        ("http://[::ffff:127.0.0.1]:9000/mcp", "http://host.docker.internal:9000/mcp"),
        ("http://LOCALHOST/mcp?q=1", "http://host.docker.internal/mcp?q=1"),
        ("http://db:9000/mcp", "http://db:9000/mcp"),
    ],
)
def test_mcp_urls_agree_with_service_hosts_on_loopback(url: str, expected: str) -> None:
    assert rewrite_loopback_url(url, "host.docker.internal") == expected


async def test_a_relay_whose_sockets_were_taken_over_is_restarted(
    tmp_path: Path, echo: int
) -> None:
    """Another proxy process sharing the state root replaced the sockets, then exited."""
    revision = _revision(LocalService(name="pg", host=UPSTREAM, port=echo))
    await asyncio.to_thread(ensure_service_relay, tmp_path, revision)
    first = service_relay._relays[tmp_path.resolve()]
    socket_path = service_socket_path(tmp_path, "pg")
    socket_path.unlink()
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(socket_path))
    await asyncio.to_thread(ensure_service_relay, tmp_path, revision)
    try:
        assert service_relay._relays[tmp_path.resolve()] is not first
        assert not first.thread.is_alive()
        assert await _exchange(tmp_path, "pg", b"back") == b"echo:back"
    finally:
        await asyncio.to_thread(stop_service_relay, tmp_path)


async def test_a_relay_that_fails_to_start_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, echo: int
) -> None:
    bound: list[socket.socket] = []
    bind = service_relay.bind_unix_socket

    def second_fails(path: Path) -> socket.socket:
        if bound:
            raise OSError("address in use")
        bound.append(bind(path))
        return bound[0]

    monkeypatch.setattr(service_relay, "bind_unix_socket", second_fails)
    revision = _revision(
        LocalService(name="pg", host=UPSTREAM, port=echo),
        LocalService(name="cache", host=UPSTREAM, port=_closed_port()),
    )
    with pytest.raises(OSError, match="address in use"):
        await asyncio.to_thread(ensure_service_relay, tmp_path, revision)
    assert bound[0].fileno() == -1
    assert not (tmp_path / "services").exists()
    assert service_relay._relays == {}


def test_a_relay_stopped_before_its_loop_runs_never_serves(tmp_path: Path) -> None:
    """A stop that beats a slow start still ends the thread once it runs."""
    (tmp_path / "services").mkdir()
    relay = service_relay._ServiceRelay(
        tmp_path,
        uuid4(),
        (LocalService(name="pg", host=UPSTREAM, port=5432),),
        loopback_alias=None,
    )
    relay.stop()
    assert not relay.thread.is_alive()
    relay = service_relay._ServiceRelay(
        tmp_path,
        uuid4(),
        (LocalService(name="pg", host=UPSTREAM, port=5432),),
        loopback_alias=None,
    )
    # The stop is queued on the loop before the thread runs it.
    relay._runner.get_loop().call_soon_threadsafe(relay._stopping.set)
    relay.start()
    relay.thread.join(5)
    assert not relay.thread.is_alive()
    relay.stop()
    assert not service_socket_path(tmp_path, "pg").exists()


def test_stopping_without_a_relay_is_harmless(tmp_path: Path) -> None:
    stop_service_relay(tmp_path / "absent")
