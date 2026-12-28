"""Local login deadlines and the native encodings used to store them."""

from __future__ import annotations

import base64
import json
import math
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypeGuard

ACCESS_KEYS = frozenset(
    {"token", "access", "accesstoken", "key", "apikey", "openaiapikey", "anthropicapikey"}
)
REFRESH_KEYS = frozenset({"refresh", "refreshtoken"})
ACCESS_EXPIRY_KEYS = frozenset({"expiresat", "expires", "expiry", "expiration"})
REFRESH_EXPIRY_KEYS = frozenset({"refreshtokenexpiresat", "refreshexpiresat", "refreshexpiry"})
LOGIN_ENDED = "loginended"
# Native clients like Claude Code can attempt refresh five minutes before expiry.
_REFRESH_SKEW_SECONDS = 300
_MILLISECOND_THRESHOLD = 10**12


def key_name(value: str) -> str:
    return value.lower().replace("_", "").replace("-", "")


def decode_jwt(value: str) -> tuple[str, Any] | None:
    """Read the claim payload without authenticating it."""
    parts = value.split(".")
    if len(parts) != 3:
        return None
    header, payload, _ = parts
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except ValueError:
        return None
    return f"{header}.{payload}", claims


def _is_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _number(value: object) -> float | None:
    if _is_number(value):
        try:
            number = float(value)
        except OverflowError:
            return None
        return number if math.isfinite(number) else None
    return None


def _timestamp_scale(value: int | float) -> int:
    return 1000 if value > _MILLISECOND_THRESHOLD else 1


def _parse_timestamp(value: object) -> float | None:
    if (number := _number(value)) is not None:
        return max(0.0, number / _timestamp_scale(number))
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            return parsed.timestamp()
    return None


def _jwt_expiry(value: str) -> float | None:
    decoded = decode_jwt(value)
    if decoded is not None and isinstance(claims := decoded[1], dict):
        return _parse_timestamp(claims.get("exp"))
    return None


@dataclass(frozen=True, slots=True)
class LoginExpiry:
    has_access: bool
    has_refresh: bool
    ended: bool
    access_expires_at: float | None
    refresh_expires_at: float | None

    @property
    def has_tokens(self) -> bool:
        return self.has_access or self.has_refresh

    @property
    def ended_without_tokens(self) -> bool:
        return self.ended and not self.has_tokens

    def is_expired(self, now: float) -> bool:
        if self.ended_without_tokens:
            return True
        skew = 0
        if self.has_refresh:
            if self.refresh_expires_at is None or self.refresh_expires_at > now:
                return False
            if not self.has_access:
                return True
            skew = _REFRESH_SKEW_SECONDS
        return self.access_expires_at is not None and self.access_expires_at <= now + skew


def login_entries(value: Any) -> Iterator[LoginExpiry]:
    """Descend through native wrappers until a token or ended marker is found."""
    if isinstance(value, list):
        for child in value:
            yield from login_entries(child)
        return
    if not isinstance(value, dict):
        return

    has_access = has_refresh = ended = False
    access_expiry = refresh_expiry = jwt_expiry = None
    children = []
    for field, raw in value.items():
        key = key_name(field)
        if isinstance(raw, (dict, list)):
            children.append(raw)
        if key in ACCESS_KEYS and isinstance(raw, str) and raw:
            has_access = True
            if jwt_expiry is None:
                jwt_expiry = _jwt_expiry(raw)
        elif key in REFRESH_KEYS:
            has_refresh |= isinstance(raw, str) and bool(raw)
        elif key == LOGIN_ENDED:
            ended |= isinstance(raw, str) and bool(raw)
        elif key in ACCESS_EXPIRY_KEYS and access_expiry is None:
            access_expiry = _parse_timestamp(raw)
        elif key in REFRESH_EXPIRY_KEYS and refresh_expiry is None:
            refresh_expiry = _parse_timestamp(raw)

    if has_access or has_refresh or ended:
        yield LoginExpiry(
            has_access,
            has_refresh,
            ended,
            access_expiry if access_expiry is not None else jwt_expiry,
            refresh_expiry,
        )
    else:
        for child in children:
            yield from login_entries(child)


ExpiryRule = Callable[[LoginExpiry], bool]


def classify_login(
    roots: Iterable[Any], *, is_expired: ExpiryRule
) -> Literal["usable", "missing", "expired"]:
    entries = [entry for root in roots for entry in login_entries(root)]
    if entries and all(is_expired(entry) for entry in entries):
        return "expired"
    if any(entry.has_tokens for entry in entries):
        return "usable"
    return "missing"


@dataclass(frozen=True, slots=True)
class RefreshDeadlines:
    access: float | None
    refresh: float | None

    @classmethod
    def from_response(cls, response: Mapping[str, Any], now: float) -> RefreshDeadlines:
        access_lifetime = _number(response.get("expires_in"))
        refresh_lifetime = _number(response.get("refresh_token_expires_in"))
        return cls(
            now + access_lifetime if access_lifetime is not None else None,
            now + refresh_lifetime
            if refresh_lifetime is not None
            else _parse_timestamp(response.get("refresh_token_expires_at")),
        )

    def encode(self, field: str, current: Any, *, rfc3339_field: str | None) -> Any:
        key = key_name(field)
        if key in ACCESS_EXPIRY_KEYS:
            deadline = self.access
        elif key in REFRESH_EXPIRY_KEYS:
            deadline = self.refresh
        else:
            return current
        if deadline is None:
            return current
        if _is_number(current):
            epoch = deadline * _timestamp_scale(current)
            return int(epoch) if math.isfinite(epoch) else current
        if key == rfc3339_field and isinstance(current, str):
            try:
                return datetime.fromtimestamp(deadline, tz=UTC).isoformat()
            except (OverflowError, OSError, ValueError):
                return current
        return current
