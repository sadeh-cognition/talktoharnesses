"""Strict Pydantic model validation."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from talktoharnesses.domain import (
    CanonicalToolResult,
    Command,
    CommandKind,
    Conversation,
    ConversationStatus,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessKind,
)
from talktoharnesses.domain.models import SubmitTurnPayload


def test_extra_fields_forbidden() -> None:
    with pytest.raises(ValidationError):
        HarnessCapabilities(
            kind=HarnessKind.GROK,
            version="1",
            unknown_field=True,  # type: ignore[call-arg]
        )


def test_harness_configuration_rejects_executable_path_kwarg() -> None:
    with pytest.raises(ValidationError):
        HarnessConfiguration(
            kind=HarnessKind.GROK,
            working_directory="/tmp",
            executable_path="/old/grok",  # type: ignore[call-arg]
        )


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValidationError):
        Conversation(
            owner_id="u1",
            status=ConversationStatus.IDLE,
            created_at=datetime(2026, 1, 1),  # naive
            updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        )


def test_utc_datetime_accepted() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    conv = Conversation(
        owner_id="u1",
        created_at=now,
        updated_at=now,
    )
    assert conv.display_title == "Untitled conversation"
    assert conv.next_event_sequence == 1


@pytest.mark.parametrize(
    ("titles", "expected"),
    [
        pytest.param(
            {
                "title_native": "Native title",
                "title_manual": "Manual title",
                "title_derived": "Derived title",
            },
            "Native title",
            id="native-first",
        ),
        pytest.param(
            {"title_manual": "Manual title", "title_derived": "Derived title"},
            "Manual title",
            id="manual-over-derived",
        ),
        pytest.param({"title_derived": "Derived title"}, "Derived title", id="derived-last"),
    ],
)
def test_display_title_prefers_native_manual_then_derived(
    titles: dict[str, str], expected: str
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    conversation = Conversation(owner_id="u1", created_at=now, updated_at=now, **titles)
    assert conversation.display_title == expected


def test_lazy_module_getattr_unknown_names() -> None:
    import talktoharnesses.application as application
    import talktoharnesses.django as django_pkg

    with pytest.raises(AttributeError):
        _ = application.not_a_real_export  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        _ = django_pkg.not_a_real_export  # type: ignore[attr-defined]


def test_tool_output_tail_byte_limit() -> None:
    big = "discarded" + "ä" * 2000 + "latest result"
    result = CanonicalToolResult(
        turn_id=uuid4(),
        tool_name="bash",
        output_tail=big,
    )
    assert len(result.output_tail.encode("utf-8")) <= 2048
    assert result.output_tail.endswith("latest result")
    assert not result.output_tail.startswith("discarded")


def test_models_reject_coercion() -> None:
    with pytest.raises(ValidationError):
        HarnessCapabilities(
            kind=HarnessKind.CODEX,
            version="1",
            supports_resume=1,  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError):
        HarnessCapabilities(
            kind=HarnessKind.CODEX,
            version="1",
            models=[],  # type: ignore[arg-type]
        )


def test_command_kind_must_match_payload() -> None:
    with pytest.raises(ValidationError):
        Command(
            conversation_id=uuid4(),
            kind=CommandKind.INTERRUPT,
            idempotency_key="key",
            payload=SubmitTurnPayload(prompt="do work"),
            created_at=datetime.now(UTC),
        )
