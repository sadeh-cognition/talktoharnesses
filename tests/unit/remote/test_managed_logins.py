"""Logins made through the API: where they are kept and how they rank."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tth_types.enums import HarnessKind

from talktoharnesses.gateway.credentials import MissingLogin
from talktoharnesses.remote.managed_logins import (
    MAX_LOGIN_BYTES,
    ManagedLogins,
    login_dir_from_env,
)
from talktoharnesses.remote.sandbox import SandboxConfig

_CODEX_LOGIN = json.dumps(
    {"tokens": {"access_token": "a", "refresh_token": "r", "account_id": "acct"}}
).encode()


def test_the_login_directory_follows_the_proxys_state() -> None:
    assert login_dir_from_env({}) is None
    assert login_dir_from_env({"HOME": "/home/op"}) == (
        "/home/op/.local/state/talktoharnesses/logins"
    )
    beside_state = {"HOME": "/home/op", "TTH_SANDBOX_STATE_DIR": "/var/lib/tth/sandboxes"}
    assert login_dir_from_env(beside_state) == "/var/lib/tth/logins"
    assert login_dir_from_env({**beside_state, "TTH_LOGIN_DIR": " /srv/logins "}) == "/srv/logins"
    # Blank counts as unset, as Compose files pass optional values.
    assert login_dir_from_env({**beside_state, "TTH_LOGIN_DIR": " "}) == "/var/lib/tth/logins"

    assert SandboxConfig.from_env({"HOME": "/home/op"}).login_dir == (
        "/home/op/.local/state/talktoharnesses/logins"
    )
    assert SandboxConfig().managed_logins() is None


def test_only_a_usable_login_is_kept(tmp_path: Path) -> None:
    logins = ManagedLogins(tmp_path / "logins")
    assert logins.file(HarnessKind.CLAUDE) == tmp_path / "logins/claude/.credentials.json"
    assert (logins.exists(HarnessKind.CODEX), logins.take(HarnessKind.CODEX)) == (False, None)

    logins.adopt(HarnessKind.CODEX, _CODEX_LOGIN)

    assert logins.exists(HarnessKind.CODEX)
    assert logins.file(HarnessKind.CODEX).read_bytes() == _CODEX_LOGIN
    newer = _CODEX_LOGIN.replace(b"acct", b"other")
    for refused, error in (
        (b"not json", ValueError),
        (b"{}", ValueError),
        (_CODEX_LOGIN + b" " * MAX_LOGIN_BYTES, ValueError),
    ):
        with pytest.raises(error):
            logins.adopt(HarnessKind.CODEX, refused)
        # The earlier login stays, and nothing half-made is left beside it.
        assert logins.file(HarnessKind.CODEX).read_bytes() == _CODEX_LOGIN
        assert sorted(path.name for path in logins.root.iterdir()) == ["codex"]
    logins.adopt(HarnessKind.CODEX, newer)
    assert logins.file(HarnessKind.CODEX).read_bytes() == newer
    # A file that holds no login of the kind yet is told apart from an unusable one.
    with pytest.raises(MissingLogin):
        logins.adopt(HarnessKind.CLAUDE, b'{"mcpOAuth": {}}')
    assert not logins.file(HarnessKind.CLAUDE).parent.exists()

    assert logins.take(HarnessKind.CODEX) == newer
    assert not (tmp_path / "logins/codex").exists()
    assert list(logins.root.iterdir()) == []
    assert logins.take(HarnessKind.CODEX) is None


def test_a_managed_login_ranks_between_a_configured_file_and_the_home_login(
    tmp_path: Path,
) -> None:
    home_login = tmp_path / "home/.codex/auth.json"
    home_login.parent.mkdir(parents=True)
    home_login.write_bytes(_CODEX_LOGIN)
    environ = {"HOME": str(tmp_path / "home"), "TTH_LOGIN_DIR": str(tmp_path / "logins")}
    config = SandboxConfig.from_env(dict(environ))
    assert config.auth_file(HarnessKind.CODEX, environ) == str(home_login)
    assert not config.login_file_configured(HarnessKind.CODEX, environ)

    managed = config.managed_logins()
    assert managed is not None
    managed.adopt(HarnessKind.CODEX, _CODEX_LOGIN)

    # Found on use: no restart after a sign-in.
    assert config.auth_file(HarnessKind.CODEX, environ) == str(managed.file(HarnessKind.CODEX))
    assert str(managed.file(HarnessKind.CODEX)) in config.current_auth_files(environ)

    elsewhere = tmp_path / "codex.json"
    elsewhere.write_bytes(_CODEX_LOGIN)
    fixed = {**environ, "TTH_SANDBOX_CODEX_AUTH_FILE": str(elsewhere)}
    for configured in (SandboxConfig.from_env(dict(fixed)), config):
        assert configured.login_file_configured(HarnessKind.CODEX, fixed)
        assert configured.auth_file(HarnessKind.CODEX, fixed) == str(elsewhere)
    # Even blank, the variable rules out both other logins.
    assert config.auth_file(HarnessKind.CODEX, {**environ, "TTH_SANDBOX_CODEX_AUTH_FILE": ""}) is (
        None
    )
