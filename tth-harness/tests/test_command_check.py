"""The command check asks the gateway, reads only a clear allow, and keeps one deadline."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from tth_harness.shared.command_check import command_allowed


@pytest.fixture
def check_server() -> Iterator[tuple[str, list[dict[str, Any]], dict[str, Any]]]:
    requests: list[dict[str, Any]] = []
    reply: dict[str, Any] = {"status": 200, "body": {"allowed": True}, "delay": 0.0, "cut": False}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            requests.append(json.loads(self.rfile.read(length)))
            body = json.dumps(reply["body"]).encode()
            self.send_response(reply["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if reply["cut"]:
                # Close the connection short of the length it announced.
                self.wfile.write(body[: len(body) // 2])
                self.close_connection = True
                return
            # Trickle the body, so that no single read waits as long as the whole.
            for byte in body:
                time.sleep(reply["delay"])
                self.wfile.write(bytes([byte]))
                self.wfile.flush()

        def log_message(self, format: str, *args: Any) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    # shutdown() waits for the next poll, 0.5 s by default.
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/__tth/command-check", requests, reply
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.delenv(name, raising=False)


def test_command_allowed_posts_the_check_and_reads_the_decision(
    monkeypatch: pytest.MonkeyPatch,
    check_server: tuple[str, list[dict[str, Any]], dict[str, Any]],
) -> None:
    url, requests, reply = check_server
    monkeypatch.setenv("TTH_COMMAND_CHECK_URL", url)
    assert command_allowed("ls", "/workspace")
    assert requests == [{"command": "ls", "cwd": "/workspace"}]
    reply["body"] = {"allowed": False, "reason": "blocked"}
    assert not command_allowed("touch x", "/workspace")
    reply["body"] = {"allowed": "yes"}
    assert not command_allowed("ls", "/workspace")
    reply["status"] = 500
    reply["body"] = {"allowed": True}
    assert not command_allowed("ls", "/workspace")


def test_command_allowed_fails_closed_without_a_reachable_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TTH_COMMAND_CHECK_URL", raising=False)
    assert not command_allowed("ls", "/workspace")
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    monkeypatch.setenv("TTH_COMMAND_CHECK_URL", f"http://127.0.0.1:{port}/__tth/command-check")
    assert not command_allowed("ls", "/workspace", deadline=1)


def test_command_allowed_denies_a_check_that_outlasts_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
    check_server: tuple[str, list[dict[str, Any]], dict[str, Any]],
) -> None:
    url, _requests, reply = check_server
    monkeypatch.setenv("TTH_COMMAND_CHECK_URL", url)
    # Every read answers well within the deadline, the whole reply does not.
    reply["delay"] = 0.05
    started = time.monotonic()
    assert not command_allowed("ls", "/workspace", deadline=0.3)
    assert time.monotonic() - started < 0.6


def test_command_allowed_denies_a_reply_cut_short_without_a_thread_error(
    monkeypatch: pytest.MonkeyPatch,
    check_server: tuple[str, list[dict[str, Any]], dict[str, Any]],
) -> None:
    url, _requests, reply = check_server
    monkeypatch.setenv("TTH_COMMAND_CHECK_URL", url)
    reply["cut"] = True
    failures: list[threading.ExceptHookArgs] = []
    monkeypatch.setattr(threading, "excepthook", failures.append)
    assert not command_allowed("ls", "/workspace")
    # The cut reply raises http.client.IncompleteRead, which is not an OSError.
    assert failures == []
