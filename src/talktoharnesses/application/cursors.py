"""Opaque keyset cursor encode/decode shared by facade list queries."""

from __future__ import annotations

import base64
import json
from collections.abc import Collection
from datetime import datetime
from typing import cast
from uuid import UUID

from talktoharnesses.domain._base import require_utc
from talktoharnesses.domain.enums import ErrorCode
from talktoharnesses.domain.errors import DomainError

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


def clamp_page_limit(limit: int | None) -> int:
    """Normalize a requested page size to the Phase 5 contract bounds."""
    if limit is None:
        return DEFAULT_PAGE_SIZE
    if limit < 1 or limit > MAX_PAGE_SIZE:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            "page limit must be between 1 and 200",
            details={"limit": limit},
        )
    return limit


def check_id_count(ids: Collection[UUID] | None, maximum: int = MAX_PAGE_SIZE) -> None:
    """Refuse a request naming more than ``maximum`` conversations."""
    if ids is not None and len(ids) > maximum:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"at most {maximum} conversation ids per request",
            details={"ids": len(ids)},
        )


def encode_cursor(*, sort: str, id: UUID) -> str:
    """Encode an opaque, versionless cursor from a sort value and UUID tie-breaker."""
    payload = {"s": sort, "i": str(id)}
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, UUID]:
    """Decode a cursor. Invalid values raise ``invalid_cursor`` (no first-page fallback)."""
    if not cursor:
        raise DomainError(ErrorCode.INVALID_CURSOR, "invalid cursor")
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data: object = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise DomainError(ErrorCode.INVALID_CURSOR, "invalid cursor") from exc
    if not isinstance(data, dict):
        raise DomainError(ErrorCode.INVALID_CURSOR, "invalid cursor")
    payload = cast(dict[str, object], data)
    sort = payload.get("s")
    raw_id = payload.get("i")
    if not isinstance(sort, str) or not isinstance(raw_id, str):
        raise DomainError(ErrorCode.INVALID_CURSOR, "invalid cursor")
    try:
        item_id = UUID(raw_id)
    except ValueError as exc:
        raise DomainError(ErrorCode.INVALID_CURSOR, "invalid cursor") from exc
    return sort, item_id


def encode_search_cursor(
    *,
    rank: int,
    updated_at: str,
    id: UUID,
    digest: str,
) -> str:
    """Encode a ranked-search keyset cursor with query digest."""
    payload = {"r": rank, "s": updated_at, "i": str(id), "d": digest}
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_search_cursor(cursor: str, *, digest: str) -> tuple[int, datetime, UUID]:
    """Decode a search cursor; reject digest mismatch as ``invalid_cursor``."""
    if not cursor:
        raise DomainError(ErrorCode.INVALID_CURSOR, "invalid cursor")
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data: object = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise DomainError(ErrorCode.INVALID_CURSOR, "invalid cursor") from exc
    if not isinstance(data, dict):
        raise DomainError(ErrorCode.INVALID_CURSOR, "invalid cursor")
    payload = cast(dict[str, object], data)
    rank = payload.get("r")
    sort = payload.get("s")
    raw_id = payload.get("i")
    cursor_digest = payload.get("d")
    if (
        type(rank) is not int
        or not isinstance(sort, str)
        or not isinstance(raw_id, str)
        or not isinstance(cursor_digest, str)
    ):
        raise DomainError(ErrorCode.INVALID_CURSOR, "invalid cursor")
    if cursor_digest != digest:
        raise DomainError(ErrorCode.INVALID_CURSOR, "cursor query digest mismatch")
    try:
        item_id = UUID(raw_id)
        updated_at = require_utc(sort)
    except ValueError as exc:
        raise DomainError(ErrorCode.INVALID_CURSOR, "invalid cursor") from exc
    return rank, updated_at, item_id
