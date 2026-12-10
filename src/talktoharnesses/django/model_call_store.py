"""Django-backed storage of turns' model calls (``application/model_calls.py``).

Three tables: one row per turn saying what its adapter answered
(``TurnModelCallsRecord``), one per model call naming the digests it sent
(``ModelCallRecord``), and one per section a conversation's calls sent, kept
once with the call that sent it first (``PromptSectionRecord``).

The first call of a section is kept up to date on every write: a capture can
be stored after a later turn's (reads run in the background), so a section a
later turn stored first moves to the earlier one; and when retention removes
turns, the sections they sent first move to the first remaining call that
sent them. Synchronous; ``DjangoPersistence`` runs these on its DB thread
after checking ownership.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from django.db import transaction
from tth_types.model_calls import (
    ModelCall,
    ModelCallSections,
    ModelCallUsage,
    PromptSection,
    PromptSectionKind,
    RecordedPromptSection,
    TurnModelCalls,
    TurnModelCallsReport,
    TurnModelCallsStatus,
)

from talktoharnesses.application.model_calls import first_uses, recorded_answer, turn_model_calls
from talktoharnesses.domain.enums import TurnStatus

from ._orm import upsert_row
from .models import ModelCallRecord, PromptSectionRecord, TurnModelCallsRecord, TurnRecord
from .projections import not_found


def record_turn_model_calls(
    conversation_id: UUID, turn_id: UUID, report: TurnModelCallsReport, *, now: datetime
) -> None:
    """``Persistence.record_turn_model_calls``."""
    with transaction.atomic():
        turn_order = (
            TurnRecord.objects.filter(conversation_id=conversation_id, turn_id=turn_id)
            .values_list("order_index", flat=True)
            .first()
        )
        if turn_order is None:
            return
        capture = report.capture
        upsert_row(
            TurnModelCallsRecord,
            "turn_id",
            turn_id,
            {
                "conversation_id": conversation_id,
                "status": report.status.value,
                "reason": report.reason,
                "unrecorded": [kind.value for kind in capture.unrecorded] if capture else [],
                "recorded_at": now,
            },
        )
        ModelCallRecord.objects.filter(turn_id=turn_id).delete()
        if capture is None:
            return
        ModelCallRecord.objects.bulk_create(
            ModelCallRecord(
                conversation_id=conversation_id,
                turn_id=turn_id,
                call_index=call.index,
                response_id=call.response_id,
                model=call.model,
                sent_at=call.sent_at,
                completed_at=call.completed_at,
                input=list(call.input),
                usage=call.usage.model_dump(mode="json") if call.usage else None,
            )
            for call in capture.calls
        )
        first = first_uses(
            (call.index, call.input) for call in sorted(capture.calls, key=lambda c: c.index)
        )
        sent = [section for section in capture.sections if section.digest in first]
        # A section an earlier turn sent keeps it; a later turn's row wins the
        # insert and is moved to this turn below.
        PromptSectionRecord.objects.bulk_create(
            (
                PromptSectionRecord(
                    conversation_id=conversation_id,
                    digest=section.digest,
                    kind=section.kind.value,
                    role=section.role,
                    title=section.title,
                    text=section.text,
                    characters=len(section.text),
                    first_turn_id=turn_id,
                    first_turn_order=turn_order,
                    first_call_index=first[section.digest],
                )
                for section in sent
            ),
            ignore_conflicts=True,
        )
        later = PromptSectionRecord.objects.filter(
            conversation_id=conversation_id,
            digest__in=[section.digest for section in sent],
            first_turn_order__gt=turn_order,
        ).only("id", "digest")
        to_update: list[PromptSectionRecord] = []
        for row in later:
            row.first_turn_id = turn_id
            row.first_turn_order = turn_order
            row.first_call_index = first[row.digest]
            to_update.append(row)
        if to_update:
            PromptSectionRecord.objects.bulk_update(
                to_update, ("first_turn_id", "first_turn_order", "first_call_index")
            )


def get_turn_model_calls(
    conversation_id: UUID, turn_id: UUID, turn_status: TurnStatus
) -> TurnModelCalls:
    """``Persistence.get_turn_model_calls`` for a turn known to be in the
    conversation."""
    row = TurnModelCallsRecord.objects.filter(turn_id=turn_id).first()
    return turn_model_calls(
        turn_id, turn_status, None if row is None else _stored_answer(conversation_id, row)
    )


def _stored_answer(conversation_id: UUID, row: TurnModelCallsRecord) -> TurnModelCalls:
    turn_id = row.turn_id
    status = TurnModelCallsStatus(row.status)
    if status is not TurnModelCallsStatus.RECORDED:
        return TurnModelCalls(turn_id=turn_id, status=status, reason=row.reason)
    calls = tuple(
        _model_call(call)
        for call in ModelCallRecord.objects.filter(turn_id=turn_id).order_by("call_index")
    )
    digests = {digest for call in calls for digest in call.input}
    sections = {
        section.digest: RecordedPromptSection(
            digest=section.digest,
            kind=PromptSectionKind(section.kind),
            role=section.role,
            title=section.title,
            characters=section.characters,
            first_turn_id=section.first_turn_id,
            first_call_index=section.first_call_index,
        )
        for section in PromptSectionRecord.objects.filter(
            conversation_id=conversation_id, digest__in=list(digests)
        ).defer("text")
    }
    return recorded_answer(
        turn_id,
        calls,
        sections,
        unrecorded=tuple(PromptSectionKind(kind) for kind in row.unrecorded),
        reason=row.reason,
    )


def _model_call(row: ModelCallRecord) -> ModelCall:
    return ModelCall(
        index=row.call_index,
        response_id=row.response_id,
        model=row.model,
        sent_at=row.sent_at,
        completed_at=row.completed_at,
        input=tuple(row.input),
        usage=ModelCallUsage.model_validate(row.usage) if row.usage else None,
    )


def get_model_call_sections(conversation_id: UUID, turn_id: UUID, index: int) -> ModelCallSections:
    """``Persistence.get_model_call_sections`` for a turn known to be in the
    conversation."""
    digests = (
        ModelCallRecord.objects.filter(turn_id=turn_id, call_index=index)
        .values_list("input", flat=True)
        .first()
    )
    if digests is None:
        raise not_found("model call")
    order = list(dict.fromkeys(digests))
    rows = {
        row.digest: row
        for row in PromptSectionRecord.objects.filter(
            conversation_id=conversation_id, digest__in=order
        )
    }
    if any(digest not in rows for digest in order):
        raise not_found("model call sections")
    return ModelCallSections(
        turn_id=turn_id,
        index=index,
        sections=tuple(
            PromptSection(
                digest=digest,
                kind=PromptSectionKind(rows[digest].kind),
                role=rows[digest].role,
                title=rows[digest].title,
                text=rows[digest].text,
            )
            for digest in order
        ),
    )


def rehome_prompt_sections(conversation_id: UUID, removed: set[UUID]) -> None:
    """After turns are removed, move the sections they sent first to the
    first remaining call that sent them, and drop the ones no call sends."""
    orphaned = list(
        PromptSectionRecord.objects.filter(
            conversation_id=conversation_id, first_turn_id__in=removed
        ).values_list("id", "digest")
    )
    if not orphaned:
        return
    needed = {digest for _, digest in orphaned}
    first: dict[str, tuple[UUID, int, int]] = {}
    remaining = (
        ModelCallRecord.objects.filter(conversation_id=conversation_id)
        .order_by("turn__order_index", "call_index")
        .values_list("turn_id", "turn__order_index", "call_index", "input")
        .iterator(chunk_size=200)
    )
    for turn_id, turn_order, call_index, digests in remaining:
        for digest in digests:
            if digest in needed:
                first[digest] = (turn_id, turn_order, call_index)
                needed.discard(digest)
        if not needed:
            break
    # One DELETE for the sections no call sends, one bulk_update for the moves.
    unused: list[int] = []
    moved_rows: list[PromptSectionRecord] = []
    for section_id, digest in orphaned:
        use = first.get(digest)
        if use is None:
            unused.append(section_id)
        else:
            turn_id, turn_order, call_index = use
            moved_rows.append(
                PromptSectionRecord(
                    id=section_id,
                    first_turn_id=turn_id,
                    first_turn_order=turn_order,
                    first_call_index=call_index,
                )
            )
    if unused:
        PromptSectionRecord.objects.filter(id__in=unused).delete()
    if moved_rows:
        PromptSectionRecord.objects.bulk_update(
            moved_rows, ("first_turn_id", "first_turn_order", "first_call_index")
        )
