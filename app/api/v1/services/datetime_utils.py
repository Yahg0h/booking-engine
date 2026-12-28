"""
Datetime normalization helpers for consistent UTC storage and lock key generation.
"""

from datetime import datetime, timezone


def normalize_start_at(value: datetime) -> datetime:
    """
    Normalizes a datetime to naive UTC truncated to whole seconds.

    - Converts timezone-aware datetimes to UTC first.
    - Treats timezone-naive datetimes as already in UTC.
    - Strips tzinfo and truncates microseconds to zero.
    """
    if value.tzinfo is None:
        utc_dt = value
    else:
        utc_dt = value.astimezone(timezone.utc).replace(tzinfo=None)

    return utc_dt.replace(microsecond=0)
