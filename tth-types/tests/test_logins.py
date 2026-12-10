from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from tth_types.enums import HarnessKind
from tth_types.logins import (
    BrowserInteraction,
    CredentialsInteraction,
    DeviceCodeInteraction,
    LoginAnswer,
    LoginField,
    LoginFlow,
    LoginOutput,
    StartLogin,
    TerminalInteraction,
    parse_login_interaction,
)

_ID = UUID("5f0c1a52-9a55-4d0e-8a8e-3c1b5f1f2a10")
_STARTED = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
_EXPIRES = datetime(2026, 12, 9, 12, 15, tzinfo=UTC)


def _flow(**fields: Any) -> LoginFlow:
    return LoginFlow(
        id=_ID, kind=HarnessKind.CODEX, started_at=_STARTED, expires_at=_EXPIRES, **fields
    )


def test_a_flow_round_trips_with_each_interaction() -> None:
    interactions = (
        BrowserInteraction(url="https://cursor.example.test/login?challenge=1"),
        DeviceCodeInteraction(url="https://auth.example.test/device", code="ABCD-12345"),
        CredentialsInteraction(
            url="https://auth.example.test/authorize",
            fields=(LoginField(name="code", label="Authentication code", secret=True),),
        ),
        TerminalInteraction(columns=120, rows=40),
    )
    for interaction in interactions:
        flow = _flow(state="waiting", interaction=interaction, output_end=42)
        assert LoginFlow.model_validate_json(flow.model_dump_json()) == flow
        assert parse_login_interaction(interaction.model_dump(mode="json")) == interaction

    assert _flow(state="waiting", interaction=interactions[1]).model_dump(mode="json") == {
        "id": str(_ID),
        "kind": "codex",
        "state": "waiting",
        "interaction": {
            "type": "device_code",
            "url": "https://auth.example.test/device",
            "code": "ABCD-12345",
            "note": None,
        },
        "failure": None,
        "message": None,
        "output_end": 0,
        "started_at": "2026-12-09T12:00:00Z",
        "expires_at": "2026-12-09T12:15:00Z",
    }


def test_a_step_can_carry_what_the_provider_needs_first() -> None:
    note = "The provider accepts this code only once a setting of the account is on."
    url = "https://auth.example.test/device"
    read = parse_login_interaction({"type": "device_code", "url": url, "code": "A-1", "note": note})
    assert read == DeviceCodeInteraction(url=url, code="A-1", note=note)
    assert BrowserInteraction(url="https://auth.example.test", note=note).note == note
    fields = (LoginField(name="code", label="Code"),)
    assert CredentialsInteraction(fields=fields, note=note).note == note

    for invalid in ("", "x" * 501):
        with pytest.raises(ValidationError):
            DeviceCodeInteraction(url=url, code="A-1", note=invalid)
    # The terminal is the CLI's own: it says what it needs itself.
    with pytest.raises(ValidationError):
        parse_login_interaction({"type": "terminal", "columns": 80, "rows": 24, "note": note})


def test_a_flow_states_only_what_its_state_allows() -> None:
    assert not _flow(state="starting").finished
    assert not _flow(state="verifying").finished
    assert _flow(state="succeeded").finished and _flow(state="cancelled").finished
    failed = _flow(state="failed", failure="expired", message="The sign-in was not finished.")
    assert failed.finished

    terminal = TerminalInteraction(columns=80, rows=24)
    for invalid in (
        {"state": "waiting"},
        {"state": "succeeded", "interaction": terminal},
        {"state": "failed"},
        {"state": "failed", "failure": "expired"},
        {"state": "cancelled", "failure": "expired", "message": "late"},
        {"state": "waiting", "interaction": terminal, "output_end": -1},
    ):
        with pytest.raises(ValidationError):
            _flow(**invalid)


@pytest.mark.parametrize(
    "value",
    [
        None,
        "https://example.test",
        {"type": "browser", "url": "http://plain.example.test"},
        {"type": "browser", "url": "https://example.test", "extra": 1},
        {"type": "device_code", "url": "https://example.test"},
        {"type": "credentials", "fields": []},
        {"type": "credentials", "fields": [{"name": "Code", "label": "Code"}]},
        {
            "type": "credentials",
            "fields": [{"name": "code", "label": "A"}, {"name": "code", "label": "B"}],
        },
        {"type": "terminal", "columns": 5, "rows": 40},
        {"type": "unknown"},
    ],
)
def test_what_an_image_reads_must_be_an_interaction(value: object) -> None:
    with pytest.raises(ValidationError):
        parse_login_interaction(value)


def test_an_answer_fits_one_kind_of_interaction() -> None:
    assert LoginAnswer(fields={"code": "abc"}).input is None
    assert LoginAnswer(input="y\r").fields == {}
    assert LoginAnswer(columns=100, rows=30).input is None
    typed_and_resized = LoginAnswer(input="q", columns=100, rows=30)
    assert LoginAnswer.model_validate_json(typed_and_resized.model_dump_json()) == typed_and_resized

    for invalid in (
        {},
        {"fields": {"code": "abc"}, "input": "x"},
        {"fields": {"code": "abc"}, "columns": 100, "rows": 30},
        {"columns": 100},
        {"fields": {"code": "x" * 8193}},
        {"input": "x" * 65537},
    ):
        with pytest.raises(ValidationError):
            LoginAnswer(**invalid)


def test_a_start_request_and_an_output_page_are_checked() -> None:
    assert StartLogin() == StartLogin(terminal=False, columns=None, rows=None)
    assert StartLogin(terminal=True, columns=100, rows=30).columns == 100
    for invalid in ({"columns": 100}, {"columns": 100, "rows": 1}, {"columns": 9999, "rows": 30}):
        with pytest.raises(ValidationError):
            StartLogin(**invalid)

    page = LoginOutput(offset=4, end=8, data="NDU2Nw==")
    assert LoginOutput.model_validate_json(page.model_dump_json()) == page
    with pytest.raises(ValidationError):
        LoginOutput(offset=8, end=4, data="")
