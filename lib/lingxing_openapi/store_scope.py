"""Parse the SID carried by an upstream record without assuming its ownership."""

from __future__ import annotations


def record_sid(value: object) -> int | None:
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        sid = int(value)
        return sid if sid > 0 else None
    return None
