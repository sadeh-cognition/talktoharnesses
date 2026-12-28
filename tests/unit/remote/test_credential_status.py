from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
from tth_types.credentials import CredentialStatus
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.public_messages import public_message
from tth_types.sandbox import SandboxPolicy, SandboxPolicyRef, SandboxPolicyRevision

from talktoharnesses.remote.credential_status import credential_statuses
from talktoharnesses.remote.isolated_sandbox import IsolatedSandbox
from talktoharnesses.remote.mount_plan import MountPlan
from talktoharnesses.remote.sandbox import SandboxConfig

_CODEX_LOGIN = {"tokens": {"access_token": "a", "refresh_token": "r", "account_id": "acct"}}


def _write(path: Path, content: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


def _statuses(environ: dict[str, str]) -> dict[HarnessKind, CredentialStatus]:
    statuses = credential_statuses(SandboxConfig.from_env(dict(environ)), environ)
    assert [status.kind for status in statuses] == list(HarnessKind)
    return {status.kind: status for status in statuses}


def test_each_kind_reports_the_credential_a_preparation_would_use(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write(home / ".codex" / "auth.json", _CODEX_LOGIN)
    # A login file the gateway cannot read.
    _write(home / ".grok" / "auth.json", "not json")
    # Signed out of Claude Code: the file stays for its MCP servers.
    _write(home / ".claude" / ".credentials.json", {"mcpOAuth": {}})
    environ = {
        "HOME": str(home),
        "TTH_SANDBOX_CURSOR_AUTH_FILE": str(tmp_path / "gone.json"),
        # A configured file that is gone is not replaced by the key.
        "CURSOR_API_KEY": "cursor-key",
        "META_API_KEY": "meta-key",
        # Blank, so no credential.
        "GEMINI_API_KEY": " ",
    }

    statuses = _statuses(environ)

    codex = statuses[HarnessKind.CODEX]
    assert (codex.state, codex.source, codex.reason, codex.message) == (
        "authenticated",
        "host_login",
        None,
        None,
    )
    assert (codex.login_file, codex.api_key_variables) == (".codex/auth.json", ("OPENAI_API_KEY",))
    muse = statuses[HarnessKind.MUSE]
    assert (muse.state, muse.source) == ("authenticated", "api_key")

    grok = statuses[HarnessKind.GROK]
    assert (grok.state, grok.source, grok.reason) == ("unknown", "host_login", "unsupported_login")
    assert grok.message

    claude = statuses[HarnessKind.CLAUDE]
    assert (claude.state, claude.source, claude.reason) == (
        "unauthenticated",
        None,
        "credential_missing",
    )
    assert claude.message is not None and "~/.claude/.credentials.json" in claude.message
    assert "ANTHROPIC_API_KEY" in claude.message

    cursor = statuses[HarnessKind.CURSOR]
    assert (cursor.state, cursor.source, cursor.reason) == (
        "unauthenticated",
        None,
        "auth_file_missing",
    )
    assert cursor.message is not None and "TTH_SANDBOX_CURSOR_AUTH_FILE" in cursor.message

    antigravity = statuses[HarnessKind.ANTIGRAVITY]
    assert (antigravity.state, antigravity.required) == ("unauthenticated", True)
    # Optional by default: its sandboxes start without a credential.
    opencode = statuses[HarnessKind.OPENCODE]
    assert (opencode.state, opencode.required, opencode.reason) == (
        "unauthenticated",
        False,
        "credential_missing",
    )
    assert opencode.message is not None and "OPENCODE_API_KEY" in opencode.message

    # A status never names a host path or a secret.
    wire = json.dumps([status.model_dump(mode="json") for status in statuses.values()])
    assert str(tmp_path) not in wire
    assert "cursor-key" not in wire and "meta-key" not in wire


def test_an_api_key_is_used_over_a_login_and_a_configured_file_is_named(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write(home / ".codex" / "auth.json", _CODEX_LOGIN)
    environ = {"HOME": str(home)}
    assert _statuses(environ)[HarnessKind.CODEX].source == "host_login"

    with_key = _statuses({**environ, "OPENAI_API_KEY": "sk-test"})[HarnessKind.CODEX]
    assert (with_key.state, with_key.source, with_key.can_sign_in) == (
        "authenticated",
        "api_key",
        False,
    )

    elsewhere = _write(tmp_path / "logins" / "codex.json", _CODEX_LOGIN)
    configured = _statuses({**environ, "TTH_SANDBOX_CODEX_AUTH_FILE": str(elsewhere)})
    assert configured[HarnessKind.CODEX].source == "configured_file"

    # Claude Code runs on its key when the login file holds no Claude login.
    _write(home / ".claude" / ".credentials.json", {"mcpOAuth": {}})
    claude = _statuses({**environ, "ANTHROPIC_API_KEY": "sk-ant"})[HarnessKind.CLAUDE]
    assert (claude.state, claude.source) == ("authenticated", "api_key")


def test_unsupported_api_key_reports_api_key_source_with_or_without_auth_file(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    environ = {
        "HOME": str(home),
        "TTH_SANDBOX_ENV_OPENCODE": "CUSTOM_API_KEY",
        "CUSTOM_API_KEY": "sk-custom",
    }

    opencode = _statuses(environ)[HarnessKind.OPENCODE]
    assert (opencode.state, opencode.source, opencode.reason) == (
        "unknown",
        "api_key",
        "unsupported_login",
    )

    # Even when a valid login file also exists, an unsupported API key fails first
    # inside CredentialVault.snapshot() and must be attributed to api_key.
    _write(home / ".local" / "share" / "opencode" / "auth.json", {"openai": {"key": "sk-openai"}})
    opencode_with_file = _statuses(environ)[HarnessKind.OPENCODE]
    assert (opencode_with_file.state, opencode_with_file.source, opencode_with_file.reason) == (
        "unknown",
        "api_key",
        "unsupported_login",
    )

    # Conversely, when the API key is valid and the login file is unreadable, blame the file.
    _write(home / ".claude" / ".credentials.json", "not json")
    claude = _statuses({"HOME": str(home), "ANTHROPIC_API_KEY": "sk-ant"})[HarnessKind.CLAUDE]
    assert (claude.state, claude.source, claude.reason) == (
        "unknown",
        "host_login",
        "unsupported_login",
    )


class _Admitted(Exception):
    """Stop preparation at its first network operation after credential admission."""


@pytest.mark.parametrize(
    ("scenario", "use_key", "rejected"),
    [
        pytest.param("ended", False, True, id="ended"),
        pytest.param("timestamp", False, True, id="timestamp-expired"),
        pytest.param("jwt", False, True, id="access-only-jwt"),
        pytest.param("refreshable", False, False, id="refreshable"),
        pytest.param("timestamp", True, False, id="timestamp-expired-with-api-key"),
        pytest.param("ended", True, False, id="ended-with-api-key"),
    ],
)
def test_status_and_sandbox_start_agree_on_login_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, use_key: bool, rejected: bool
) -> None:
    now = int(time.time())
    claims = base64.urlsafe_b64encode(json.dumps({"exp": now - 60}).encode()).decode().rstrip("=")
    document = {
        "ended": {"tokens": {"access_token": "", "loginEnded": "time_limit"}},
        "timestamp": {"tokens": {"access_token": "a", "expiresAt": now - 60}},
        "jwt": {"tokens": {"access_token": f"eyJhbGciOiJSUzI1NiJ9.{claims}.sig"}},
        "refreshable": {
            "tokens": {
                "access_token": "a",
                "expiresAt": now - 60,
                "refresh_token": "r",
                "refreshTokenExpiresAt": now + 3600,
            }
        },
    }[scenario]
    path = _write(tmp_path / "configured.json", document)
    environ = {"HOME": str(tmp_path), "TTH_SANDBOX_CODEX_AUTH_FILE": str(path)}
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if use_key:
        environ["OPENAI_API_KEY"] = "sk-test"
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    reads = 0
    read_text = Path.read_text

    def count_reads(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal reads
        if self == path:
            reads += 1
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", count_reads)
    status = _statuses(environ)[HarnessKind.CODEX]
    status_reads = reads

    config = SandboxConfig.from_env(environ)
    manager = IsolatedSandbox(
        config,
        store=None,
        revision=SandboxPolicyRevision(
            ref=SandboxPolicyRef(id=uuid4(), revision=1),
            policy=SandboxPolicy(project_root=str(tmp_path)),
        ),
        name="scope",
        mount_plan=MountPlan.for_roots((str(tmp_path),), ()),
        state_root=tmp_path / "private",
    )
    client = Mock()
    monkeypatch.setattr(manager, "_docker_client", Mock(return_value=client))
    monkeypatch.setattr(manager, "_ensure_gateway_image", Mock())
    client.networks.get.side_effect = _Admitted
    if rejected:
        with pytest.raises(DomainError) as refused:
            manager._ensure_container(HarnessKind.CODEX, "control")
        assert (status.state, status.source, status.reason) == (
            "unknown",
            "configured_file",
            "credential_expired",
        )
        failure = refused.value
        assert failure.code == ErrorCode.SANDBOX_UNAVAILABLE
        assert failure.details["reason"] == status.reason
        assert public_message(failure.code, details=failure.details) == status.message
        client.networks.get.assert_not_called()
    else:
        source = "api_key" if use_key else "configured_file"
        assert (status.state, status.source, status.reason) == ("authenticated", source, None)
        with pytest.raises(_Admitted):
            manager._ensure_container(HarnessKind.CODEX, "control")
    assert status_reads == 1
    assert reads - status_reads == 1
