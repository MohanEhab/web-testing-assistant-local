"""Small time helpers so every part of the model layer writes and reads times the same way.

All times are UTC. Stored times are ISO 8601 strings such as "2026-11-12T12:30:00.123+00:00".
"""

from __future__ import annotations

from datetime import datetime, timezone


def utc_now() -> datetime:
    """The current time in UTC, with its time zone set."""
    return datetime.now(timezone.utc)


def as_utc(moment: datetime) -> datetime:
    """The same moment in UTC. A time without a time zone is taken to be UTC already."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def to_iso(moment: datetime) -> str:
    """An ISO 8601 UTC string with milliseconds, for example "2026-11-12T12:30:00.123+00:00"."""
    return as_utc(moment).isoformat(timespec="milliseconds")


def parse_iso(text: str) -> datetime:
    """Read an ISO 8601 time written by any part of the app ("Z" and "+00:00" both work)."""
    return as_utc(datetime.fromisoformat(text.replace("Z", "+00:00")))
