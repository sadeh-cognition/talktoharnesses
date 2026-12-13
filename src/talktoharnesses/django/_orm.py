"""Small Django ORM and serialization helpers shared across storage modules."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from django.db import models
from django.db.models.functions import Now
from pydantic import BaseModel, TypeAdapter

from talktoharnesses.domain.enums import ErrorCode
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.models import ApprovalMatcher, ApprovalRuleScope

from .models import ConversationAggregate

_ModelT = TypeVar("_ModelT", bound=BaseModel)

SCOPE_ADAPTER: TypeAdapter[ApprovalRuleScope] = TypeAdapter(ApprovalRuleScope)
MATCHER_ADAPTER: TypeAdapter[ApprovalMatcher] = TypeAdapter(ApprovalMatcher)

LEASE_COLUMNS: tuple[str, ...] = (
    "conversation_id",
    "runtime_worker_id",
    "runtime_fence",
    "runtime_lease_expires_at",
)

COMMIT_COLUMNS: tuple[str, ...] = (
    *LEASE_COLUMNS,
    "version",
    "next_event_sequence",
    "deleted_at",
)


def dump_json(model: BaseModel) -> dict[str, object]:
    """Serialize a domain Pydantic model into its JSON-compatible dict form."""
    return model.model_dump(mode="json")


def load_model(model: type[_ModelT], value: object) -> _ModelT:
    """Validate stored JSON column data back into a strict domain model."""
    # Rows hold ``model_dump(mode="json")`` output. Domain models are strict, so
    # validate in lax mode to accept the serialized UUID/enum/datetime forms
    # without re-encoding the row to JSON text first.
    return model.model_validate(value, strict=False)


def optimistic_conflict(expected: int, actual: int) -> DomainError:
    return DomainError(
        ErrorCode.OPTIMISTIC_CONFLICT,
        "optimistic concurrency conflict",
        details={"expected": expected, "actual": actual},
    )


def locked_aggregates() -> models.QuerySet[ConversationAggregate]:
    """Aggregate rows locked for update, each read with the database clock.

    ``db_now`` lets the owner check compare leases without a second query.
    """
    return ConversationAggregate.objects.select_for_update().annotate(db_now=Now())


def upsert_row(
    model: type[models.Model],
    key: str,
    value: object,
    defaults: Mapping[str, Any],
    *,
    insert_only: Mapping[str, Any] | None = None,
) -> None:
    """Insert the row whose ``key`` is ``value``, or update its ``defaults`` columns.

    Stores what ``update_or_create`` would, in one INSERT ... ON CONFLICT DO
    UPDATE instead of a savepoint, a locking read of the row and a second
    write. Columns outside ``defaults`` (including ``insert_only``) keep their
    stored values on conflict.
    """
    fields = {key: value, **(insert_only or {}), **defaults}
    model._default_manager.bulk_create(
        [model(**fields)],
        update_conflicts=True,
        unique_fields=(key,),
        update_fields=tuple(defaults),
    )
