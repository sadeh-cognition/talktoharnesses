"""Django-Ninja API tests for provider credentials and sign-in routes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client
from tth_types.credentials import CredentialStatus
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.logins import (
    DeviceCodeInteraction,
    LoginAnswer,
    LoginFlow,
    LoginOutput,
    StartLogin,
)

from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.django.api.errors import domain_error_response
from talktoharnesses.django.auth import issue_token_sync
from talktoharnesses.remote.credential_status import credential_statuses
from talktoharnesses.remote.sandbox import SandboxConfig
from talktoharnesses.remote.sandbox_auth import CredentialAdmissionError


def _now() -> datetime:
    return datetime(2026, 8, 8, 16, 0, 0, tzinfo=UTC)


@pytest.fixture
def user(db: Any) -> Any:
    User: Any = get_user_model()
    return User.objects.create_user(username="api-user", password="x")


@pytest.fixture
def auth_header(user: Any) -> str:
    token = issue_token_sync(user)
    return f"Bearer {token.token}"


def _post_json(client: Client, path: str, payload: dict[str, Any], **headers: str) -> Any:
    post: Any = client.post
    return post(
        path,
        data=json.dumps(payload),
        content_type="application/json",
        **headers,
    )


@pytest.mark.django_db(transaction=True)
def test_credentials_route(
    service: TalkToHarnessesService, auth_header: str, tmp_path: Path
) -> None:
    client = Client()
    path = "/api/v1/credentials"

    assert client.get(path).status_code == 401
    # Without a sandbox layer no credential is resolved for any kind.
    empty = client.get(path, HTTP_AUTHORIZATION=auth_header)
    assert (empty.status_code, empty.json()) == (200, [])

    login = tmp_path / "claude.json"
    login.write_text('{"claudeAiOauth": {"loginEnded": "time_limit"}}')
    environ = {"HOME": str(tmp_path), "TTH_SANDBOX_CLAUDE_AUTH_FILE": str(login)}
    config = SandboxConfig.from_env(environ)
    claude = next(
        status
        for status in credential_statuses(config, environ)
        if status.kind is HarnessKind.CLAUDE
    )

    statuses = (
        CredentialStatus(
            kind=HarnessKind.CODEX,
            state="authenticated",
            source="host_login",
            login_file=".codex/auth.json",
            api_key_variables=("OPENAI_API_KEY",),
        ),
        CredentialStatus(
            kind=HarnessKind.OPENCODE,
            state="unauthenticated",
            required=False,
            reason="credential_missing",
            message="no OpenCode credentials on the TalkToHarnesses host",
            login_file=".local/share/opencode/auth.json",
        ),
        claude,
    )

    async def read() -> tuple[CredentialStatus, ...]:
        return statuses

    service._credentials = read
    listed = client.get(path, HTTP_AUTHORIZATION=auth_header)
    assert listed.status_code == 200, listed.content
    assert listed.json() == [status.model_dump(mode="json") for status in statuses]
    credentials = config.host_credentials(HarnessKind.CLAUDE, environ)
    with pytest.raises(CredentialAdmissionError) as refused:
        credentials.admit(seed="test")
    failure = domain_error_response(refused.value)
    message = listed.json()[-1]["message"]
    assert message == json.loads(failure.content)["message"]
    assert "update the credential file that TTH_SANDBOX_CLAUDE_AUTH_FILE names" in message
    assert str(tmp_path) not in message


class _RecordingLogins:
    """Stands in for the sign-in layer and records what the routes ask of it."""

    def __init__(self, flow: LoginFlow) -> None:
        self.flow = flow
        self.calls: list[tuple[Any, ...]] = []

    def _known(self, login_id: UUID) -> LoginFlow:
        if login_id != self.flow.id:
            raise DomainError(ErrorCode.NOT_FOUND, "no such sign-in")
        return self.flow

    async def begin(self, kind: HarnessKind, request: StartLogin) -> LoginFlow:
        self.calls.append(("begin", kind, request))
        return self.flow

    def get(self, kind: HarnessKind, login_id: UUID) -> LoginFlow:
        return self._known(login_id)

    def list(self, kind: HarnessKind) -> tuple[LoginFlow, ...]:
        return (self.flow,)

    async def answer(self, kind: HarnessKind, login_id: UUID, answer: LoginAnswer) -> LoginFlow:
        self.calls.append(("answer", kind, login_id, answer))
        return self._known(login_id)

    async def cancel(self, kind: HarnessKind, login_id: UUID) -> LoginFlow:
        self.calls.append(("cancel", kind, login_id))
        return self._known(login_id)

    def output(self, kind: HarnessKind, login_id: UUID, after: int = 0) -> LoginOutput:
        self._known(login_id)
        return LoginOutput(offset=after, end=after + 3, data="YWJj")

    async def events(
        self, kind: HarnessKind, login_id: UUID, after: int = 0, *, keepalive: float = 15.0
    ) -> AsyncIterator[LoginFlow | LoginOutput | None]:
        yield self.flow
        yield None
        yield self.output(kind, login_id, after)

    async def sign_out(self, kind: HarnessKind) -> bool:
        self.calls.append(("sign_out", kind))
        return True


@pytest.mark.django_db(transaction=True)
def test_provider_sign_in_routes(
    service: TalkToHarnessesService, auth_header: str, user: Any
) -> None:
    client = Client()
    base = "/api/v1/credentials/codex"
    flow = LoginFlow(
        id=uuid4(),
        kind=HarnessKind.CODEX,
        state="waiting",
        interaction=DeviceCodeInteraction(url="https://auth.example.test/device", code="ABCD-1234"),
        started_at=_now(),
        expires_at=_now() + timedelta(minutes=15),
    )
    wire = flow.model_dump(mode="json")
    one = f"{base}/logins/{flow.id}"
    logins = _RecordingLogins(flow)
    service._provider_logins = logins

    def call(method: str, path: str, body: dict[str, Any] | None = None, **headers: str) -> Any:
        if body is not None:
            return _post_json(client, path, body, **headers)
        send: Any = getattr(client, method)
        return send(path, **headers)

    routes: list[tuple[str, str, dict[str, Any] | None]] = [
        ("post", f"{base}/logins", {}),
        ("get", f"{base}/logins", None),
        ("get", one, None),
        ("post", f"{one}/respond", {"input": "x"}),
        ("post", f"{one}/cancel", None),
        ("get", f"{one}/output", None),
        ("get", f"{one}/events", None),
        ("delete", base, None),
    ]
    # Signing a kind in or out, and reading a sign-in's codes, is not every user's.
    for method, path, body in routes:
        assert call(method, path, body).status_code == 401, path
        denied = call(method, path, body, HTTP_AUTHORIZATION=auth_header)
        assert denied.status_code == 403, (path, denied.content)
        assert denied.json() == {"code": "permission_denied", "message": "permission denied"}
    assert logins.calls == []

    user.user_permissions.add(Permission.objects.get(codename="manage_provider_logins"))
    headers = {"HTTP_AUTHORIZATION": auth_header}

    started = call(
        "post", f"{base}/logins", {"terminal": True, "columns": 100, "rows": 30}, **headers
    )
    assert (started.status_code, started.json()) == (201, wire)
    assert logins.calls[-1] == (
        "begin",
        HarnessKind.CODEX,
        StartLogin(terminal=True, columns=100, rows=30),
    )
    listed = call("get", f"{base}/logins", **headers)
    assert (listed.status_code, listed.json()) == (200, [wire])
    got = call("get", one, **headers)
    assert (got.status_code, got.json()) == (200, wire)
    assert call("get", f"{base}/logins/{uuid4()}", **headers).status_code == 404
    assert call("get", "/api/v1/credentials/nonesuch/logins", **headers).status_code == 422

    answered = call("post", f"{one}/respond", {"fields": {"code": "abc"}}, **headers)
    assert (answered.status_code, answered.json()) == (200, wire)
    assert logins.calls[-1] == (
        "answer",
        HarnessKind.CODEX,
        flow.id,
        LoginAnswer(fields={"code": "abc"}),
    )
    both = call("post", f"{one}/respond", {"fields": {"code": "abc"}, "input": "x"}, **headers)
    assert both.status_code == 422

    cancelled = call("post", f"{one}/cancel", **headers)
    assert (cancelled.status_code, logins.calls[-1]) == (
        200,
        ("cancel", HarnessKind.CODEX, flow.id),
    )
    output = call("get", f"{one}/output?after=4", **headers)
    assert (output.status_code, output.json()) == (200, {"offset": 4, "end": 7, "data": "YWJj"})

    events = call("get", f"{one}/events?after=4", **headers)
    assert (events.status_code, events["Content-Type"]) == (200, "text/event-stream")

    async def read() -> bytes:
        return b"".join([chunk async for chunk in events.streaming_content])

    stream = asyncio.run(read()).decode()
    assert stream == (
        f"event: state\ndata: {flow.model_dump_json()}\n\n"
        ": keepalive\n\n"
        'event: output\ndata: {"offset":4,"end":7,"data":"YWJj"}\n\n'
    )
    assert call("get", f"{base}/logins/{uuid4()}/events", **headers).status_code == 404

    signed_out = call("delete", base, **headers)
    assert (signed_out.status_code, logins.calls[-1]) == (204, ("sign_out", HarnessKind.CODEX))

    # A host that runs no sign-ins says so instead of failing.
    service._provider_logins = None
    unavailable = call("post", f"{base}/logins", {}, **headers)
    assert (unavailable.status_code, unavailable.json()["code"]) == (422, "invalid_state")
