"""Windows import portability and POSIX-only host runtime guards."""

from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

import pytest
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessMcpServer

from talktoharnesses import remote as remote_pkg
from talktoharnesses.django import asgi as asgi_mod
from talktoharnesses.remote import _posix, custom_images, mcp_relay, scope_layout
from talktoharnesses.remote.sandbox_mounts import split_mount_roots


def test_remote_modules_import_without_fcntl() -> None:
    """Client/config and host modules must import cleanly when fcntl is absent."""
    script = """
import sys
from importlib.abc import MetaPathFinder

class BlockFcntl(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "fcntl":
            raise ModuleNotFoundError("No module named 'fcntl'", name="fcntl")
        return None

sys.modules.pop("fcntl", None)
sys.meta_path.insert(0, BlockFcntl())

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.gateway.server import GatewayConfig
from talktoharnesses.remote import (
    RemoteHarnessAdapter,
    RemoteProcessHandle,
    SandboxConfig,
    SandboxManager,
    SplitEndpoint,
    build_remote_adapter_registry,
)
from talktoharnesses.remote import custom_images, mcp_relay, scope_layout
from talktoharnesses.remote.credential_table import credential_table
from talktoharnesses.remote.docker_ops import base_image, kind_slug
from talktoharnesses.remote.sandbox import credentialed_kinds

config = SandboxConfig.from_env({"HOME": "/tmp/home", "OPENAI_API_KEY": "sk-test"})
assert config.mount_roots == ("/tmp/home/dev",) or config.mount_roots == (r"\\tmp\\home\\dev",)
assert HarnessKind.CODEX in credentialed_kinds({"HOME": "/tmp/home", "OPENAI_API_KEY": "sk-test"})
assert base_image(HarnessKind.PRIME_AGENT, "v1") == "tth-prime-agent:v1"
assert kind_slug(HarnessKind.PRIME_AGENT) == "prime-agent"
assert credential_table()
assert all(
    symbol is not None
    for symbol in (
        GatewayConfig,
        RemoteHarnessAdapter,
        RemoteProcessHandle,
        SandboxManager,
        SplitEndpoint,
        build_remote_adapter_registry,
        custom_images,
        mcp_relay,
        scope_layout,
    )
)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_remote_package_unknown_attribute_raises_attribute_error() -> None:
    with pytest.raises(AttributeError, match="no attribute 'does_not_exist'"):
        remote_pkg.__getattr__("does_not_exist")


def test_posix_host_guards_fail_clearly_on_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(_posix.sys, "platform", "win32")

    with pytest.raises(RuntimeError, match="Docker or WSL2"):
        _posix.ensure_posix_host()

    with pytest.raises(RuntimeError, match="Docker or WSL2"):
        _posix.flock_exclusive(io.StringIO())

    with pytest.raises(RuntimeError, match="Docker or WSL2"):
        _posix.host_uid_gid()

    with pytest.raises(RuntimeError, match="Docker or WSL2"):
        asgi_mod._build_components()

    layout = scope_layout.ScopeLayout("tth-scope-0123456789abcdef01234567", tmp_path)
    with pytest.raises(RuntimeError, match="Docker or WSL2"), layout.locked():
        pass

    with (
        pytest.raises(RuntimeError, match="Docker or WSL2"),
        custom_images.image_lock(tmp_path, "tth-claude-custom:abc"),
    ):
        pass

    with pytest.raises(RuntimeError, match="Docker or WSL2"):
        mcp_relay.register_mcp_servers(
            tmp_path,
            "seed",
            (HarnessMcpServer(name="srv", url="https://example.test/mcp"),),
        )

    with pytest.raises(RuntimeError, match="Docker or WSL2"):
        mcp_relay.bind_unix_socket(tmp_path / "mcp.sock")

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("raw", "windows", "expected"),
    [
        (
            "/srv/projects: /home/agent-host/work :",
            False,
            ("/srv/projects", "/home/agent-host/work"),
        ),
        ("", False, ()),
        (r"C:\Users\dev", True, (r"C:\Users\dev",)),
        (r"C:\Users\dev;D:\work", True, (r"C:\Users\dev", r"D:\work")),
        (r"C:\Users\dev:D:\work", True, (r"C:\Users\dev", r"D:\work")),
        (r"C:;D:\work", True, ("C:", r"D:\work")),
        (r"C::D:\work", True, ("C:", r"D:\work")),
        ("C:/Users/dev : D:/work ", True, ("C:/Users/dev", "D:/work")),
        (
            "/srv/projects: /home/agent-host/work :",
            True,
            ("/srv/projects", "/home/agent-host/work"),
        ),
        ("~/dev", True, ("~/dev",)),
        ("  ;  ", True, ()),
    ],
)
def test_split_mount_roots_handles_posix_and_windows_paths(
    raw: str, windows: bool, expected: tuple[str, ...]
) -> None:
    assert split_mount_roots(raw, windows=windows) == expected


def test_docker_ops_base_image_and_slug_need_no_posix() -> None:
    from talktoharnesses.remote.docker_ops import base_image, kind_slug

    assert kind_slug(HarnessKind.CLAUDE) == "claude"
    assert base_image(HarnessKind.CLAUDE, "latest") == "tth-claude:latest"
