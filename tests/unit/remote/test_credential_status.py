from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from tth_types.credentials import (
    CredentialReason,
    CredentialSource,
    CredentialState,
    CredentialStatus,
)
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.public_messages import public_message

from talktoharnesses.remote.credential_status import credential_statuses
from talktoharnesses.remote.sandbox import SandboxConfig
from talktoharnesses.remote.sandbox_auth import CredentialAdmissionError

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


_PAST = 1_577_836_800
_EXPIRED_CLAIMS = base64.urlsafe_b64encode(json.dumps({"exp": _PAST}).encode()).decode().rstrip("=")
_ENDED = {"tokens": {"access_token": "", "loginEnded": "time_limit"}}
_EXPIRED = {"tokens": {"access_token": "a", "expiresAt": _PAST}}
_REJECTED = ("unknown", "configured_file", "credential_expired", ErrorCode.SANDBOX_UNAVAILABLE)
_WITH_API_KEY = ("authenticated", "api_key", None, None)


@pytest.mark.parametrize(
    ("document", "api_keys", "expected"),
    [
        pytest.param(_ENDED, {}, _REJECTED, id="ended"),
        pytest.param(
            {"tokens": None},
            {},
            (
                "unknown",
                "configured_file",
                "unsupported_login",
                ErrorCode.CREDENTIAL_PROXY_UNSUPPORTED,
            ),
            id="cleared-codex-without-a-key",
        ),
        pytest.param(_EXPIRED, {}, _REJECTED, id="timestamp-expired"),
        pytest.param(
            {"tokens": {"access_token": f"eyJhbGciOiJSUzI1NiJ9.{_EXPIRED_CLAIMS}.sig"}},
            {},
            _REJECTED,
            id="access-only-jwt",
        ),
        pytest.param(
            {"tokens": {"access_token": "a", "expiresAt": _PAST, "refresh_token": "r"}},
            {},
            ("authenticated", "configured_file", None, None),
            id="refreshable",
        ),
        pytest.param(_EXPIRED, {"OPENAI_API_KEY": "key"}, _WITH_API_KEY, id="expired-with-api-key"),
        pytest.param(_ENDED, {"OPENAI_API_KEY": "key"}, _WITH_API_KEY, id="ended-with-api-key"),
    ],
)
def test_status_and_sandbox_start_agree_on_login_admission(
    tmp_path: Path,
    document: dict[str, Any],
    api_keys: dict[str, str],
    expected: tuple[
        CredentialState, CredentialSource | None, CredentialReason | None, ErrorCode | None
    ],
) -> None:
    path = _write(tmp_path / "configured.json", document)
    environ = {"HOME": str(tmp_path), "TTH_SANDBOX_CODEX_AUTH_FILE": str(path), **api_keys}
    kind = HarnessKind.CODEX
    status = _statuses(environ)[kind]
    credentials = SandboxConfig.from_env(environ).host_credentials(kind, environ)

    try:
        credentials.admit(seed="test")
    except CredentialAdmissionError as error:
        admitted = ("unknown" if error.source else "unauthenticated", error.source, error.reason)
        code, message = error.code, error.public_message
    else:
        admitted = ("authenticated", credentials.source, None)
        code = message = None
    assert (status.state, status.source, status.reason) == admitted == expected[:3]
    assert (code, message) == (expected[3], status.message)


def test_each_admission_decision_reads_the_login_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path / "configured.json", _CODEX_LOGIN)
    environ = {"HOME": str(tmp_path), "TTH_SANDBOX_CODEX_AUTH_FILE": str(path)}
    config = SandboxConfig.from_env(environ)
    original_read = Path.read_text
    reads = []

    def count_reads(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == path:
            reads.append(self)
        return original_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", count_reads)
    _statuses(environ)
    assert reads == [path]
    reads.clear()
    config.host_credentials(HarnessKind.CODEX, environ).admit(seed="test")
    assert reads == [path]


@pytest.mark.parametrize(
    ("source", "relative_path", "fix"),
    [
        ("host_login", ".codex/auth.json", "sign in again so that ~/.codex/auth.json is updated"),
        (
            "configured_file",
            "configured.json",
            "update the credential file that TTH_SANDBOX_CODEX_AUTH_FILE names",
        ),
        ("managed_login", "managed/codex/auth.json", "sign in again through TalkToHarnesses"),
    ],
)
def test_expired_login_guidance_follows_its_source(
    tmp_path: Path, source: str, relative_path: str, fix: str
) -> None:
    _write(tmp_path / ".codex" / "auth.json", _CODEX_LOGIN)
    path = _write(tmp_path / relative_path, _EXPIRED)
    environ = {"HOME": str(tmp_path), "TTH_LOGIN_DIR": str(tmp_path / "managed")}
    if source == "configured_file":
        environ["TTH_SANDBOX_CODEX_AUTH_FILE"] = str(path)
    kind = HarnessKind.CODEX
    status = _statuses(environ)[kind]
    assert (status.state, status.source, status.reason) == ("unknown", source, "credential_expired")
    assert status.message is not None and fix in status.message
    assert str(tmp_path) not in status.message
    credentials = SandboxConfig.from_env(environ).host_credentials(kind, environ)
    with pytest.raises(CredentialAdmissionError) as refused:
        credentials.admit(seed="test")
    assert public_message(refused.value.code, details=refused.value.details) == status.message


def test_optional_kind_refuses_a_present_expired_login(tmp_path: Path) -> None:
    path = _write(
        tmp_path / ".local/share/opencode/auth.json",
        {"openai": {"type": "oauth", "access": "stale", "expires": _PAST}},
    )
    environ = {"HOME": str(tmp_path)}
    kind = HarnessKind.OPENCODE
    config = SandboxConfig.from_env(environ)
    status = _statuses(environ)[kind]
    assert (status.required, status.state, status.reason) == (
        False,
        "unknown",
        "credential_expired",
    )
    with pytest.raises(CredentialAdmissionError, match="have expired"):
        config.host_credentials(kind, environ).admit(seed="test")
    path.unlink()
    assert config.host_credentials(kind, environ).admit(seed="test") == ({}, None)


@pytest.mark.parametrize(
    ("kind", "variable"),
    [
        (HarnessKind.CLAUDE, "ANTHROPIC_API_KEY"),
        (HarnessKind.CODEX, "OPENAI_API_KEY"),
        (HarnessKind.OPENCODE, "OPENAI_API_KEY"),
    ],
)
def test_standalone_api_key_is_admitted(tmp_path: Path, kind: HarnessKind, variable: str) -> None:
    environ = {
        "HOME": str(tmp_path),
        f"TTH_SANDBOX_ENV_{kind.value.upper()}": variable,
        variable: "key",
    }
    status = _statuses(environ)[kind]
    assert (status.state, status.source, status.reason) == ("authenticated", "api_key", None)
    credentials = SandboxConfig.from_env(environ).host_credentials(kind, environ)
    virtual_env, document = credentials.admit(seed="test")
    assert set(virtual_env) == {variable}
    assert document is None


@pytest.mark.parametrize(
    ("document", "state", "source", "reason"),
    [
        pytest.param(None, "unauthenticated", None, "credential_missing", id="no-file"),
        pytest.param(
            {"anthropic": {"type": "oauth", "access": "old", "expires": _PAST}},
            "unknown",
            "host_login",
            "credential_expired",
            id="expired",
        ),
        pytest.param(
            {"cursor": {"type": "api_key", "key": "other"}},
            "unauthenticated",
            None,
            "credential_missing",
            id="missing-entry",
        ),
        pytest.param(
            {"ANTHROPIC_API_KEY": "key"},
            "unauthenticated",
            None,
            "credential_missing",
            id="bare-top-level-key",
        ),
        pytest.param(
            {"prime-inference": {"type": "api_key", "key": "file-key"}},
            "authenticated",
            "host_login",
            None,
            id="usable",
        ),
    ],
)
def test_prime_agent_credentials_come_from_its_login_file(
    tmp_path: Path,
    document: dict[str, Any] | None,
    state: str,
    source: str | None,
    reason: str | None,
) -> None:
    if document is not None:
        _write(tmp_path / ".prime/agent/auth.json", document)
    environ = {
        "HOME": str(tmp_path),
        "TTH_LOGIN_DIR": str(tmp_path / "managed"),
        "TTH_SANDBOX_ENV_PRIME_AGENT": "PRIME_API_KEY",
        "PRIME_API_KEY": "key",
    }
    kind = HarnessKind.PRIME_AGENT
    status = _statuses(environ)[kind]
    assert (status.state, status.source, status.reason) == (state, source, reason)
    assert status.api_key_variables == ()
    assert status.can_sign_in
    credentials = SandboxConfig.from_env(environ).host_credentials(kind, environ)
    if reason is None:
        virtual_env, virtual_login = credentials.admit(seed="test")
        assert virtual_env == {}
        assert virtual_login is not None
        return

    with pytest.raises(CredentialAdmissionError) as refused:
        credentials.admit(seed="test")
    assert (refused.value.source, refused.value.reason) == (source, reason)
    assert status.message == refused.value.public_message
    assert "PRIME_API_KEY" not in refused.value.public_message


def test_optional_kind_refuses_a_file_without_its_own_login(tmp_path: Path) -> None:
    path = _write(tmp_path / ".claude/.credentials.json", {"mcpOAuth": {}})
    environ = {"HOME": str(tmp_path), "TTH_SANDBOX_CREDENTIAL_OPTIONAL": "claude"}
    kind = HarnessKind.CLAUDE
    config = SandboxConfig.from_env(environ)
    status = _statuses(environ)[kind]
    assert (status.required, status.state, status.reason) == (
        False,
        "unauthenticated",
        "credential_missing",
    )
    with pytest.raises(CredentialAdmissionError) as refused:
        config.host_credentials(kind, environ).admit(seed="test")
    assert refused.value.reason == "credential_missing"
    path.unlink()
    assert config.host_credentials(kind, environ).admit(seed="test") == ({}, None)
