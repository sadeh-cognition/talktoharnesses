"""Model-call capture wire models."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from tth_types.model_calls import (
    ModelCall,
    ModelCallUsage,
    PromptSection,
    PromptSectionKind,
    TurnModelCallsCapture,
    TurnModelCallsReport,
    TurnModelCallsStatus,
    section_digest,
)


def test_a_section_digest_covers_kind_role_and_text() -> None:
    digest = section_digest(PromptSectionKind.MESSAGE, "user", "hi")
    assert len(digest) == 64
    assert digest == section_digest(PromptSectionKind.MESSAGE, "user", "hi")
    assert digest != section_digest(PromptSectionKind.MESSAGE, "assistant", "hi")
    assert digest != section_digest(PromptSectionKind.TOOL_OUTPUT, "user", "hi")
    assert section_digest(PromptSectionKind.OTHER, None, "x") == section_digest(
        PromptSectionKind.OTHER, "", "x"
    )


def test_a_report_round_trips_and_carries_a_capture_only_when_recorded() -> None:
    turn_id = uuid4()
    digest = section_digest(PromptSectionKind.TOOLS, "developer", "[]")
    report = TurnModelCallsReport(
        status=TurnModelCallsStatus.RECORDED,
        capture=TurnModelCallsCapture(
            turn_id=turn_id,
            calls=(
                ModelCall(
                    index=0,
                    sent_at=datetime(2026, 11, 19, tzinfo=UTC),
                    input=(digest,),
                    usage=ModelCallUsage(input_tokens=5, cached_input_tokens=2),
                ),
            ),
            sections=(
                PromptSection(
                    digest=digest,
                    kind=PromptSectionKind.TOOLS,
                    role="developer",
                    title="Tools",
                    text="[]",
                ),
            ),
        ),
    )
    assert TurnModelCallsReport.model_validate_json(report.model_dump_json()) == report

    with pytest.raises(ValidationError):
        TurnModelCallsReport(status=TurnModelCallsStatus.RECORDED)
    with pytest.raises(ValidationError):
        TurnModelCallsReport(status=TurnModelCallsStatus.NOT_RECORDED, capture=report.capture)
    assert TurnModelCallsReport.model_validate_json(
        '{"status": "unavailable", "reason": "gone"}'
    ) == TurnModelCallsReport(status=TurnModelCallsStatus.UNAVAILABLE, reason="gone")
