"""Minimal strict protobuf wire reader for reading harness SQLite blobs.

Vendored across splits that decode protobuf records and kept identical by
``scripts/check_split_drift.py``.
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime

__all__ = [
    "ProtoField",
    "all_bytes",
    "first_bytes",
    "first_int",
    "first_str",
    "packed_varints",
    "proto_fields",
    "proto_timestamp",
    "read_varint",
]

ProtoField = tuple[int, int, int | bytes]


def read_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    length = len(data)
    while pos < length:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not (byte & 0x80):
            return value, pos
        if shift > 70:
            break
    msg = "truncated protobuf varint"
    raise ValueError(msg)


def proto_fields(data: bytes) -> list[ProtoField]:
    """Decode top-level protobuf fields as ``(field_number, wire_type, value)``.

    Raises ``ValueError`` on field number 0, truncated payloads, or unknown
    wire types so corrupt blobs never silently decode as empty records.
    """
    fields: list[ProtoField] = []
    pos = 0
    length = len(data)
    while pos < length:
        key, pos = read_varint(data, pos)
        field_num = key >> 3
        wire = key & 7
        if field_num == 0:
            msg = "invalid protobuf field number 0"
            raise ValueError(msg)
        if wire == 0:
            val, pos = read_varint(data, pos)
            fields.append((field_num, wire, val))
        elif wire == 1:
            if pos + 8 > length:
                msg = "truncated protobuf fixed64 field"
                raise ValueError(msg)
            fields.append((field_num, wire, int.from_bytes(data[pos : pos + 8], "little")))
            pos += 8
        elif wire == 5:
            if pos + 4 > length:
                msg = "truncated protobuf fixed32 field"
                raise ValueError(msg)
            fields.append((field_num, wire, int.from_bytes(data[pos : pos + 4], "little")))
            pos += 4
        elif wire == 2:
            size, pos = read_varint(data, pos)
            if pos + size > length:
                msg = "truncated protobuf length-delimited field"
                raise ValueError(msg)
            fields.append((field_num, wire, data[pos : pos + size]))
            pos += size
        else:
            msg = f"unsupported protobuf wire type {wire}"
            raise ValueError(msg)
    return fields


def first_bytes(fields: list[ProtoField], number: int) -> bytes | None:
    for fnum, wire, val in fields:
        if fnum == number and wire == 2 and isinstance(val, bytes):
            return val
    return None


def all_bytes(fields: list[ProtoField], number: int) -> list[bytes]:
    return [
        val for fnum, wire, val in fields if fnum == number and wire == 2 and isinstance(val, bytes)
    ]


def first_int(fields: list[ProtoField], number: int) -> int | None:
    for fnum, wire, val in fields:
        if fnum == number and wire == 0 and isinstance(val, int):
            return val
    return None


def first_str(fields: list[ProtoField], number: int) -> str | None:
    raw = first_bytes(fields, number)
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def packed_varints(data: bytes) -> list[int]:
    values: list[int] = []
    pos = 0
    length = len(data)
    while pos < length:
        val, pos = read_varint(data, pos)
        values.append(val)
    return values


def proto_timestamp(blob: bytes | None) -> datetime | None:
    if not blob:
        return None
    try:
        fields = proto_fields(blob)
    except ValueError:
        return None
    seconds = first_int(fields, 1)
    if seconds is None or seconds <= 0:
        return None
    nanos = first_int(fields, 2) or 0
    with contextlib.suppress(OverflowError, OSError, ValueError):
        return datetime.fromtimestamp(seconds + nanos / 1_000_000_000, tz=UTC)
    return None
