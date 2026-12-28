from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

import pytest
from tth_types.enums import HarnessKind

from talktoharnesses.gateway.credential_expiry import LoginExpiry
from talktoharnesses.gateway.credentials import (
    CredentialVault,
    ExpiredLogin,
    MissingLogin,
    UnsupportedCredential,
    atomic_json,
)

_NOW = 1_800_000_000
_EXPIRED_JWT = (
    "eyJhbGciOiJSUzI1NiJ9."
    + base64.urlsafe_b64encode(json.dumps({"exp": _NOW - 60}).encode()).decode().rstrip("=")
    + ".sig"
)
_CLOSED_CLAUDE = {"accessToken": "", "refreshToken": "", "expiresAt": 0}
_OLD_OPENCODE = {"type": "oauth", "access": "old", "expires": (_NOW - 60) * 1000}


def test_ended_claude_login(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    atomic_json(path, {"claudeAiOauth": {**_CLOSED_CLAUDE, "loginEnded": "time_limit"}})
    with pytest.raises(ExpiredLogin, match="has expired"):
        CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path).snapshot()


def test_cleared_claude_login(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    atomic_json(path, {"claudeAiOauth": _CLOSED_CLAUDE})
    with pytest.raises(MissingLogin, match="holds no Claude Code login") as problem:
        CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path).snapshot()
    assert type(problem.value) is MissingLogin


@pytest.mark.parametrize("ended", [False, True], ids=["cleared", "ended"])
def test_cleared_claude_login_falls_back_to_api_key(tmp_path: Path, ended: bool) -> None:
    path = tmp_path / "auth.json"
    entry = {**_CLOSED_CLAUDE, **({"loginEnded": "time_limit"} if ended else {})}
    atomic_json(path, {"claudeAiOauth": entry})
    env, document = CredentialVault(
        kind=HarnessKind.CLAUDE,
        seed="scope",
        auth_file=path,
        api_keys={"ANTHROPIC_API_KEY": "real-key"},
    ).snapshot()
    assert document is None and list(env) == ["ANTHROPIC_API_KEY"]


def test_unknown_field_in_ended_claude_login_fails_with_api_key(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    atomic_json(
        path,
        {
            "claudeAiOauth": {
                **_CLOSED_CLAUDE,
                "loginEnded": "time_limit",
                "custom_secret": "never-allow",
            }
        },
    )
    with pytest.raises(UnsupportedCredential, match="unsupported field"):
        CredentialVault(
            kind=HarnessKind.CLAUDE,
            seed="scope",
            auth_file=path,
            api_keys={"ANTHROPIC_API_KEY": "real-key"},
        ).admit(now=_NOW)


@pytest.mark.parametrize(
    ("access_lifetime", "refresh_lifetime", "expired"),
    [(120, -3600, True), (7200, -3600, False), (-60, 86400, False)],
    ids=["inside-refresh-window", "access-has-hours-left", "still-refreshable"],
)
def test_login_expiry_uses_refresh_skew(
    access_lifetime: int, refresh_lifetime: int, expired: bool
) -> None:
    login = LoginExpiry(True, True, False, _NOW + access_lifetime, _NOW + refresh_lifetime)
    assert login.is_expired(_NOW) is expired


@pytest.mark.parametrize(
    ("kind", "document", "expired"),
    [
        pytest.param(
            HarnessKind.CODEX,
            {"tokens": {"access_token": _EXPIRED_JWT}},
            True,
            id="access-only-jwt",
        ),
        pytest.param(
            HarnessKind.CODEX,
            {
                "tokens": {
                    "access_token": _EXPIRED_JWT,
                    "refresh_token": "r",
                }
            },
            False,
            id="jwt-with-refresh",
        ),
        pytest.param(
            HarnessKind.OPENCODE,
            {"openai": _OLD_OPENCODE, "anthropic": {"type": "api", "key": "sk-ant"}},
            False,
            id="one-valid-provider",
        ),
        pytest.param(
            HarnessKind.OPENCODE, {"openai": _OLD_OPENCODE}, True, id="all-providers-expired"
        ),
    ],
)
def test_login_entries_determine_admission(
    tmp_path: Path, kind: HarnessKind, document: dict[str, Any], expired: bool
) -> None:
    path = tmp_path / "auth.json"
    atomic_json(path, document)
    vault = CredentialVault(kind=kind, seed="scope", auth_file=path)
    if expired:
        with pytest.raises(ExpiredLogin):
            vault.admit(now=_NOW)
    else:
        _, virtual = vault.admit(now=_NOW)
        assert virtual is not None


@pytest.mark.parametrize("scale", [1, 1000], ids=["seconds", "milliseconds"])
def test_anthropic_refresh_admits_metadata_and_updates_refresh_expiry(
    tmp_path: Path, scale: int
) -> None:
    path = tmp_path / ".credentials.json"
    atomic_json(
        path,
        {
            "claudeAiOauth": {
                "accessToken": "old-access",
                "refreshToken": "old-refresh",
                "expiry": 1792948223 * scale,
                "expiration": 1792948223 * scale,
                "refreshTokenExpiresAt": 1795540223 * scale,
            }
        },
    )
    vault = CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path)
    vault.snapshot()
    before = time.time()
    response = vault.refreshed(
        {
            "token_type": "Bearer",
            "access_token": "rotated-access",
            "refresh_token": "rotated-refresh",
            "expires_in": 28800,
            "refresh_token_expires_in": 86400,
            "scope": "user:inference",
            "token_uuid": "tok-uuid-1",
            "account": {"uuid": "acct-uuid-1", "email_address": "person@example.com"},
            "organization": {"uuid": "org-uuid-1", "name": "Org"},
        },
        "anthropic",
    )
    assert "rotated-" not in json.dumps(response)
    assert response["token_uuid"] == "tok-uuid-1"
    assert response["account"]["email_address"] == "person@example.com"
    assert response["organization"]["uuid"] == "org-uuid-1"
    host = json.loads(path.read_text())["claudeAiOauth"]
    assert host["accessToken"] == "rotated-access"
    assert host["refreshToken"] == "rotated-refresh"
    after = time.time()
    for field in ("expiry", "expiration"):
        assert int((before + 28800) * scale) <= host[field] <= int((after + 28800) * scale)
    assert (
        int((before + 86400) * scale)
        <= host["refreshTokenExpiresAt"]
        <= int((after + 86400) * scale)
    )


@pytest.mark.parametrize("native_scale", [1, 1000], ids=["native-seconds", "native-milliseconds"])
@pytest.mark.parametrize(
    "response_scale", [1, 1000], ids=["response-seconds", "response-milliseconds"]
)
def test_refresh_absolute_deadline_preserves_native_units(
    tmp_path: Path, native_scale: int, response_scale: int
) -> None:
    path = tmp_path / "auth.json"
    atomic_json(
        path,
        {
            "claudeAiOauth": {
                "accessToken": "a",
                "refreshToken": "r",
                "refreshTokenExpiresAt": _NOW * native_scale,
            }
        },
    )
    vault = CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path)
    vault.snapshot()
    deadline = _NOW + 3600
    vault.refreshed(
        {"refresh_token": "rotated", "refresh_token_expires_at": deadline * response_scale},
        "anthropic",
    )
    login = json.loads(path.read_text())["claudeAiOauth"]
    assert login["refreshTokenExpiresAt"] == deadline * native_scale
    assert login["refreshToken"] == "rotated"
