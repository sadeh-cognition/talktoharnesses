"""Small Django ORM helpers shared across storage modules."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.db import models


def upsert_row(
    model: type[models.Model], key: str, value: object, defaults: Mapping[str, Any]
) -> None:
    """Insert the row whose ``key`` is ``value``, or update its ``defaults`` columns.

    Stores what ``update_or_create`` would, in one INSERT ... ON CONFLICT DO
    UPDATE instead of a savepoint, a locking read of the row and a second
    write. Columns outside ``defaults`` keep their stored values.
    """
    model._default_manager.bulk_create(
        [model(**{key: value, **defaults})],
        update_conflicts=True,
        unique_fields=(key,),
        update_fields=tuple(defaults),
    )
