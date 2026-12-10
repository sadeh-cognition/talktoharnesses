"""Synchronous Django storage operations for configured harnesses and probes.

``DjangoPersistence`` runs these functions on its DB thread via ``@_db_thread``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID

from django.db import transaction

from talktoharnesses.application.cursors import clamp_page_limit, encode_cursor
from talktoharnesses.domain.enums import ConversationStatus, ErrorCode
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.models import (
    HarnessCapabilities,
    HarnessInstance,
    HarnessProbeProjection,
    HarnessProjection,
    Page,
)

from .models import ConversationBindingRecord, HarnessRecord
from .projections import (
    apply_desc_datetime_cursor,
    harness_from_row,
    not_found,
    probe_from_row,
)

_HARNESS_PROJECTION_COLUMNS = (
    "harness_id",
    "owner_id",
    "name",
    "kind",
    "configuration",
    "created_at",
)

_HARNESS_PROBE_COLUMNS = (
    "harness_id",
    "last_probe",
    "last_probed_at",
)


@transaction.atomic
def create_harness(harness: HarnessInstance) -> HarnessProjection:
    row = HarnessRecord.objects.create(
        harness_id=harness.id,
        owner_id=harness.owner_id,
        name=harness.name,
        kind=harness.kind.value,
        configuration=harness.configuration.model_dump(mode="json"),
        created_at=harness.created_at,
    )
    return harness_from_row(row)


def list_harnesses(
    owner_id: str,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[HarnessProjection]:
    page_size = clamp_page_limit(limit)
    qs = (
        HarnessRecord.objects.filter(owner_id=owner_id)
        .only(*_HARNESS_PROJECTION_COLUMNS)
        .order_by("-created_at", "-harness_id")
    )
    qs = apply_desc_datetime_cursor(qs, cursor, "created_at", "harness_id")
    rows = list(qs[: page_size + 1])
    items = rows[:page_size]
    next_cursor = None
    if len(rows) > page_size and items:
        last = items[-1]
        next_cursor = encode_cursor(sort=last.created_at.isoformat(), id=last.harness_id)
    return Page(items=tuple(harness_from_row(r) for r in items), next_cursor=next_cursor)


def get_harness(harness_id: UUID, owner_id: str) -> HarnessProjection:
    row = (
        HarnessRecord.objects.filter(harness_id=harness_id, owner_id=owner_id)
        .only(*_HARNESS_PROJECTION_COLUMNS)
        .first()
    )
    if row is None:
        raise not_found("harness")
    return harness_from_row(row)


def get_harness_with_probe(
    harness_id: UUID, owner_id: str
) -> tuple[HarnessProjection, HarnessProbeProjection | None]:
    row = HarnessRecord.objects.filter(harness_id=harness_id, owner_id=owner_id).first()
    if row is None:
        raise not_found("harness")
    probe = (
        probe_from_row(row)
        if row.last_probe is not None and row.last_probed_at is not None
        else None
    )
    return harness_from_row(row), probe


def harness_exists(harness_id: UUID, owner_id: str) -> bool:
    return HarnessRecord.objects.filter(harness_id=harness_id, owner_id=owner_id).exists()


@transaction.atomic
def delete_harness(harness_id: UUID, owner_id: str) -> None:
    row = (
        HarnessRecord.objects.select_for_update()
        .filter(harness_id=harness_id, owner_id=owner_id)
        .only("harness_id")
        .first()
    )
    if row is None:
        raise not_found("harness")
    if ConversationBindingRecord.objects.filter(
        harness_instance_id=harness_id,
        is_active=True,
        conversation__status__in=(
            ConversationStatus.RUNNING.value,
            ConversationStatus.WAITING.value,
            ConversationStatus.BACKGROUND_ACTIVE.value,
        ),
    ).exists():
        raise DomainError(ErrorCode.HARNESS_IN_USE, "harness has an active turn")
    row.delete()


@transaction.atomic
def save_harness_probe(
    harness_id: UUID,
    owner_id: str,
    capabilities: HarnessCapabilities,
    probed_at: datetime,
) -> HarnessProbeProjection:
    updated = HarnessRecord.objects.filter(harness_id=harness_id, owner_id=owner_id).update(
        last_probe=capabilities.model_dump(mode="json"),
        last_probed_at=probed_at,
    )
    if not updated:
        raise not_found("harness")
    return HarnessProbeProjection(
        harness_id=harness_id,
        capabilities=capabilities,
        probed_at=probed_at,
    )


def get_harness_probe(harness_id: UUID, owner_id: str) -> HarnessProbeProjection:
    row = (
        HarnessRecord.objects.filter(harness_id=harness_id, owner_id=owner_id)
        .only(*_HARNESS_PROBE_COLUMNS)
        .first()
    )
    if row is None:
        raise not_found("harness")
    return probe_from_row(row)


def list_configured_harnesses_for_readiness() -> tuple[HarnessProjection, ...]:
    rows = HarnessRecord.objects.only(*_HARNESS_PROJECTION_COLUMNS).order_by("harness_id")
    return tuple(harness_from_row(row) for row in rows)


def has_fresh_harness_probe(now: datetime, max_age_seconds: int = 300) -> bool:
    cutoff = now - timedelta(seconds=max_age_seconds)
    return HarnessRecord.objects.filter(last_probed_at__gt=cutoff).exists()
