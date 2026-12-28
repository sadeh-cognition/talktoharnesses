from __future__ import annotations

import json
from pathlib import Path

from tth_types.credentials import CredentialStatus
from tth_types.enums import HarnessKind

from talktoharnesses.remote.credential_status import credential_statuses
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


def test_expired_and_ended_claude_logins_report_credential_expired(tmp_path: Path) -> None:
    import time

    now_ms = int(time.time() * 1000)
    home = tmp_path / "home"
    creds = home / ".claude" / ".credentials.json"
    environ = {"HOME": str(home)}

    # 1. Refresh token already expired, access token inside the 5-minute refresh window.
    _write(
        creds,
        {
            "claudeAiOauth": {
                "accessToken": "still-present-access",
                "refreshToken": "expired-refresh",
                "expiresAt": now_ms + 60_000,
                "refreshTokenExpiresAt": now_ms - 3_600_000,
            }
        },
    )
    claude = _statuses(environ)[HarnessKind.CLAUDE]
    assert (claude.state, claude.source, claude.reason) == (
        "unauthenticated",
        None,
        "credential_expired",
    )
    assert claude.message is not None and "expired" in claude.message

    # With ANTHROPIC_API_KEY set, the sandbox uses the key instead of the expired login.
    with_key = _statuses({**environ, "ANTHROPIC_API_KEY": "sk-ant"})[HarnessKind.CLAUDE]
    assert (with_key.state, with_key.source, with_key.reason) == ("authenticated", "api_key", None)

    # 2. Access token still has hours left even though refresh token expired: still usable.
    _write(
        creds,
        {
            "claudeAiOauth": {
                "accessToken": "still-valid-access",
                "refreshToken": "expired-refresh",
                "expiresAt": now_ms + 7_200_000,
                "refreshTokenExpiresAt": now_ms - 3_600_000,
            }
        },
    )
    still_valid = _statuses(environ)[HarnessKind.CLAUDE]
    assert (still_valid.state, still_valid.source, still_valid.reason) == (
        "authenticated",
        "host_login",
        None,
    )

    # 3. Access token expired, but refresh token is not expired (still refreshable).
    _write(
        creds,
        {
            "claudeAiOauth": {
                "accessToken": "old-access",
                "refreshToken": "valid-refresh",
                "expiresAt": now_ms - 60_000,
                "refreshTokenExpiresAt": now_ms + 86_400_000,
            }
        },
    )
    refreshable = _statuses(environ)[HarnessKind.CLAUDE]
    assert (refreshable.state, refreshable.source) == ("authenticated", "host_login")

    # 4. Host CLI cleared tokens and wrote loginEnded: "time_limit".
    _write(
        creds,
        {
            "mcpOAuth": {},
            "claudeAiOauth": {
                "accessToken": "",
                "refreshToken": "",
                "expiresAt": 0,
                "refreshTokenExpiresAt": now_ms - 3_600_000,
                "loginEnded": "time_limit",
            },
        },
    )
    ended = _statuses(environ)[HarnessKind.CLAUDE]
    assert (ended.state, ended.source, ended.reason) == (
        "unauthenticated",
        None,
        "credential_expired",
    )
    # API key fallback still works when Claude's login has ended.
    ended_with_key = _statuses({**environ, "ANTHROPIC_API_KEY": "sk-ant"})[HarnessKind.CLAUDE]
    assert (ended_with_key.state, ended_with_key.source) == ("authenticated", "api_key")
