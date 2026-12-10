"""The idempotent ``talktoharnesses_issue_token`` management command."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError

from talktoharnesses.application.provider_logins import MANAGE_PROVIDER_LOGINS
from talktoharnesses.django.auth import (
    AuthenticationFailed,
    authenticate_bearer_sync,
    issue_token_sync,
    rotate_token_sync,
)
from talktoharnesses.django.models import ApiToken

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def no_token_in_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TALKTOHARNESSES_API_TOKEN", raising=False)


def _issue(*args: str) -> dict[str, Any]:
    out = StringIO()
    call_command("talktoharnesses_issue_token", *args, stdout=out, stderr=StringIO())
    return json.loads(out.getvalue())


def _authenticates(token: str) -> bool:
    try:
        authenticate_bearer_sync(f"Bearer {token}")
    except AuthenticationFailed:
        return False
    return True


def test_first_run_creates_a_service_user_and_issues_a_token() -> None:
    result = _issue()

    assert set(result) == {"username", "token", "expires_at", "reused"}
    assert result["username"] == "agentbahn" and result["reused"] is False
    user: Any = get_user_model().objects.get(username="agentbahn")
    assert user.is_active and not user.has_usable_password()
    assert authenticate_bearer_sync(f"Bearer {result['token']}").pk == user.pk
    expires_at = datetime.fromisoformat(result["expires_at"])
    assert expires_at.utcoffset() == timedelta(0)
    assert abs(expires_at - ApiToken.objects.get(user_id=user.pk).expires_at) < timedelta(seconds=1)


def test_the_service_user_signs_kinds_in_only_when_allowed_to() -> None:
    _issue()
    user: Any = get_user_model().objects.get(username="agentbahn")
    assert not user.has_perm(MANAGE_PROVIDER_LOGINS)

    again = _issue("--allow-provider-logins")

    # Fetched again: Django caches a user's permissions on the instance.
    allowed: Any = get_user_model().objects.get(username="agentbahn")
    assert allowed.has_perm(MANAGE_PROVIDER_LOGINS)
    assert again["username"] == "agentbahn"
    # A later run without the option leaves the permission in place.
    _issue()
    kept: Any = get_user_model().objects.get(username="agentbahn")
    assert kept.has_perm(MANAGE_PROVIDER_LOGINS)


def test_rerun_reuses_the_current_token_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _issue("--username", "svc")
    monkeypatch.setenv("TALKTOHARNESSES_API_TOKEN", first["token"])

    second = _issue("--username", "svc")

    assert second == {**first, "reused": True}
    assert _authenticates(first["token"])


def test_current_token_file_takes_precedence_over_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _issue()
    current = tmp_path / "current-token"
    current.write_text(first["token"] + "\n")
    monkeypatch.setenv("TALKTOHARNESSES_API_TOKEN", "not-a-token")

    second = _issue("--current-token-file", str(current))

    assert second["reused"] is True and second["token"] == first["token"]


def test_token_expiring_within_the_window_is_reissued(
    settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.TALKTOHARNESSES_TOKEN_TTL = timedelta(days=3)
    first = _issue()
    monkeypatch.setenv("TALKTOHARNESSES_API_TOKEN", first["token"])
    err = StringIO()

    out = StringIO()
    call_command("talktoharnesses_issue_token", stdout=out, stderr=err)
    second = json.loads(out.getvalue())

    assert second["reused"] is False and second["token"] != first["token"]
    assert not _authenticates(first["token"]) and _authenticates(second["token"])
    assert "every run issues a new token" in err.getvalue()
    # A shorter window accepts the same lifetime.
    monkeypatch.setenv("TALKTOHARNESSES_API_TOKEN", second["token"])
    assert _issue("--min-valid-days", "2")["reused"] is True


def test_force_always_issues(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _issue()
    monkeypatch.setenv("TALKTOHARNESSES_API_TOKEN", first["token"])

    second = _issue("--force")

    assert second["reused"] is False and second["token"] != first["token"]
    assert not _authenticates(first["token"])


def test_output_file_holds_only_the_token_and_is_reused(tmp_path: Path) -> None:
    output = tmp_path / "secrets" / "tth-token"

    first = _issue("--output-file", str(output))

    assert "token" not in first and first["reused"] is False
    token = output.read_text()
    assert token == token.strip() and _authenticates(token)
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert [path.name for path in output.parent.iterdir()] == ["tth-token"]
    modified = output.stat().st_mtime_ns

    second = _issue("--output-file", str(output))

    assert second == {**first, "reused": True}
    assert output.read_text() == token and output.stat().st_mtime_ns == modified


def test_output_file_receives_a_reused_environment_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _issue()
    monkeypatch.setenv("TALKTOHARNESSES_API_TOKEN", first["token"])
    output = tmp_path / "tth-token"
    output.write_text("stale")

    result = _issue("--output-file", str(output))

    assert result["reused"] is True
    assert output.read_text() == first["token"]
    assert stat.S_IMODE(output.stat().st_mode) == 0o600


@pytest.mark.parametrize("current", ["garbage", "foreign"])
def test_invalid_or_foreign_current_token_is_replaced(
    monkeypatch: pytest.MonkeyPatch, current: str
) -> None:
    user_model: Any = get_user_model()
    other = user_model.objects.create_user(username="someone-else", password="x")
    foreign = issue_token_sync(other).token
    monkeypatch.setenv("TALKTOHARNESSES_API_TOKEN", foreign if current == "foreign" else current)

    result = _issue()

    assert result["reused"] is False and result["token"] != foreign
    assert _authenticates(result["token"])
    # Another user's token is never touched.
    assert _authenticates(foreign)


def test_existing_user_keeps_its_password_and_inactive_user_is_refused() -> None:
    user_model: Any = get_user_model()
    user = user_model.objects.create_user(username="svc", password="secret")
    _issue("--username", "svc")
    user.refresh_from_db()
    assert user.check_password("secret")

    user.is_active = False
    user.save(update_fields=("is_active",))
    with pytest.raises(CommandError, match="inactive"):
        _issue("--username", "svc")


def test_reported_expiry_is_utc(settings: Any) -> None:
    settings.TALKTOHARNESSES_TOKEN_TTL = timedelta(days=10)
    result = _issue()
    expires_at = datetime.fromisoformat(result["expires_at"])
    assert result["expires_at"].endswith("+00:00")
    assert timedelta(days=9, hours=23) < expires_at - datetime.now(UTC) <= timedelta(days=10)


def test_token_rotated_elsewhere_is_kept_while_valid(tmp_path: Path) -> None:
    """``serve`` reruns the command on every start; a client that rotated its token
    through the API must keep working, though the token file is now stale."""
    output = tmp_path / "tth-token"
    _issue("--output-file", str(output))
    written = output.read_text()
    rotated = rotate_token_sync(f"Bearer {written}").token
    err = StringIO()
    out = StringIO()

    call_command(
        "talktoharnesses_issue_token", "--output-file", str(output), stdout=out, stderr=err
    )

    result = json.loads(out.getvalue())
    assert result["replaced"] is True and result["reused"] is False and "token" not in result
    assert _authenticates(rotated)
    assert output.read_text() == written
    assert "was replaced" in err.getvalue() and "--force" in err.getvalue()
    # Once the replacement has expired, the file gets a new token.
    row = ApiToken.objects.get()
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    row.save(update_fields=("expires_at",))
    renewed = _issue("--output-file", str(output))
    assert "replaced" not in renewed and _authenticates(output.read_text())
    # --force always issues, invalidating the replacement.
    rotated = rotate_token_sync(f"Bearer {output.read_text()}").token
    assert _issue("--output-file", str(output), "--force")["reused"] is False
    assert not _authenticates(rotated)


def test_a_token_signed_with_another_key_is_reissued(
    settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a signing key change no stored token works, so nothing is kept."""
    first = _issue()
    monkeypatch.setenv("TALKTOHARNESSES_API_TOKEN", first["token"])
    settings.TALKTOHARNESSES_JWT_SIGNING_KEY = "another-signing-key-with-at-least-32-bytes"

    result = _issue()

    assert "replaced" not in result and result["reused"] is False
    assert _authenticates(result["token"])


def test_current_token_near_expiry_is_renewed_despite_an_older_one(
    settings: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older token beside the current one must not pass for a rotated-away client."""
    settings.TALKTOHARNESSES_TOKEN_TTL = timedelta(days=3)
    older = _issue()["token"]
    output = tmp_path / "tth-token"
    _issue("--output-file", str(output), "--force")
    current = output.read_text()
    monkeypatch.setenv("TALKTOHARNESSES_API_TOKEN", older)

    result = _issue("--output-file", str(output))

    assert "replaced" not in result and result["reused"] is False
    assert output.read_text() != current and _authenticates(output.read_text())


def test_missing_output_file_gets_a_token_despite_a_replaced_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The client reads the file, so a stale variable cannot leave it without a token."""
    stale = _issue()["token"]
    rotate_token_sync(f"Bearer {stale}")
    monkeypatch.setenv("TALKTOHARNESSES_API_TOKEN", stale)
    output = tmp_path / "tth-token"

    result = _issue("--output-file", str(output))

    assert "replaced" not in result and result["reused"] is False
    assert _authenticates(output.read_text())


def test_replaced_variable_token_is_kept_without_an_output_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale = _issue()["token"]
    rotated = rotate_token_sync(f"Bearer {stale}").token
    monkeypatch.setenv("TALKTOHARNESSES_API_TOKEN", stale)

    result = _issue()

    assert result["replaced"] is True and "token" not in result
    assert _authenticates(rotated)
